# ce-runner

[中文版](README_zh.md)

Orchestrate [claw-eval](https://github.com/claw-eval/claw-eval) evaluation tasks through the openclaw agent. Handles agent execution, session-to-trace conversion, and LLM-judge grading.

## Quick Start

```bash
# 1. Clone the anolisa monorepo and enter this runner
git clone https://github.com/agentic-os-org/ANOLISA.git anolisa
cd anolisa/benchmark/claweval-runner

# 2. One-shot environment setup (see below for what it does).
#    This also clones the pinned claw-eval sources into ./claw-eval.
MODEL_API_KEY=sk-xxx python scripts/setup_env.py

# 3. Run via `uv run` (uses the .venv created by setup, no activation needed).
#    Pass --config so the run picks up claw-eval/config.yaml (not auto-loaded).
uv run ce-runner run claw-eval/tasks/T001zh_email_triage --config claw-eval/config.yaml
uv run ce-runner batch --prefix T --range 1-5 --parallel 4 --config claw-eval/config.yaml
```

> **Always invoke commands with `uv run <cmd>`.** It auto-resolves the project's `.venv`, ensures the right interpreter / dependencies, and avoids stale shell PATH issues. `source .venv/bin/activate` is supported but discouraged.

## Prerequisites

These must be installed **before** running `setup_env.py`:

- Docker >= 24.0 (daemon running)
- Node.js >= 18 (for the `openclaw` CLI)
- openclaw **= 2026.4.22** (`openclaw --version`) — **Only version 4.22 has been fully tested; other versions may have compatibility issues. Strongly recommend using 4.22.**
- Python >= 3.11

`MODEL_API_KEY` should be exported (optionally `MODEL_BASE_URL`, `MODEL_ID`); otherwise the model-config step is skipped.

## Environment Setup

`scripts/setup_env.py` is idempotent and end-to-end. It runs the following steps:

| Step | Action |
|------|--------|
| 1 | Check prerequisites: Python >= 3.11, git, curl, Docker, Node.js >= 18, npm, openclaw = 2026.4.22 |
| 2 | Clone the pinned `claw-eval` sources into `claw-eval/` (repo + revision pinned in `scripts/setup_env.py`) |
| 3 | Ensure `uv` package manager (standalone binary install via curl) |
| 4 | Create `./.venv` via `uv venv`; inject `VIRTUAL_ENV` + `PATH` |
| 5 | Install ce-runner `[dev]` + claw-eval `[mock,sandbox]` + sandbox-server reqs via `uv pip` |
| 6 | Run `scripts/configure_openclaw.py` to set openclaw config (with pre/post gateway health check) |
| 7 | Ensure openclaw gateway service: `install` if missing/disabled, `start` if stopped |
| 8 | Run `scripts/configure_model.py --non-interactive`, which reads `MODEL_API_KEY` from the environment (forwarding optional `MODEL_BASE_URL`, `MODEL_ID`, `JUDGE_MODEL_ID`; skipped if `MODEL_API_KEY` is unset/blank) |
| 9 | Install `mcporter` via npm (required for MCP tool dispatch) |
| 10 | Save the first `claw-eval/Dockerfile.agent` as `.bak` and remove TUNA mirror lines. Both writes are staged. Setup preserves the first backup and stops if it detects an intervening edit. After a failed write, fix the cause and retry. |
| 11 | `docker build -t claw-eval-agent:latest -f claw-eval/Dockerfile.agent claw-eval/` |
| 12 | Download + extract task fixtures from Hugging Face (videos, etc.; `--skip-fixtures` to skip). Fixture downloads validate HTTP 200/206 `Content-Length` and `Content-Range` bounds (continuing bounded multi-range 206 transfers until the declared total), reject empty, truncated, overlong, or unknown-total (`/*`) responses, flush and `fsync`, and verify the on-disk `.part` byte size before atomically publishing the archive (keeping non-empty `.part` files for resume and removing empty `.part` files on failure). |
| 13 | Verify: `ce-runner --help`, `claw-eval --help`, `openclaw gateway status`, Docker, env cleanliness |

When `setup_env.py` prints a command in verbose or failure output, embedded URL userinfo and recognized credential query/fragment values are masked (for example, `https://***@api.example.com/v1?token=***`). The child process still receives the original arguments.

`setup_env.py`, `debug_task.py`, and `generate_trial_reports.py` reconfigure stdout and stderr with `errors="replace"` so Unicode status lines and report paths do not abort under legacy console encodings such as cp936 or cp1252. Subprocess text captured by `setup_env.py` and `ce_runner.tool_injector` is decoded as UTF-8 with replacement for invalid bytes instead of using the host locale.

After setup, prefix every command with `uv run` (e.g. `uv run ce-runner --help`, `uv run pytest`, `uv run python scripts/list_tasks.py`). `ce-runner` and `claw-eval` are exposed as console scripts inside the venv and resolved automatically by `uv run`.

`scripts/configure_openclaw.py` exits with an error and leaves `openclaw.json`
unchanged if the file contains `NaN`, `Infinity` or a number that would change
when rewritten, such as `1e400` or a decimal with too many digits. Correct that
number and run the script again. The same applies if one object contains the same
key twice, for example two top-level `agents` sections, because a rewrite would
keep only the last one. Merge the entries or remove the one you do not need. The
error does not name the key; many editors highlight duplicate JSON keys.
When resolving `--config`, `OPENCLAW_CONFIG`, or the default `~/.openclaw/openclaw.json`,
the script rejects blank explicit paths, Unicode `Cc` control characters, trailing
platform path separators, directories, non-directory ancestors, and leading `~`
expansion when no non-blank, control-free home directory is available, while preserving
literal spaces and `./~/...` paths (anchored to the current directory).
`CE_RESERVE_TOKENS` likewise rejects Unicode `Cc` control characters (including
leading/trailing newlines, tabs, and `U+0085`), underscores, and non-ASCII digits
before blank fallback, requiring a positive ASCII integer when set.

`ce-runner` follows the same rules when it registers or removes task tools. It
does not start a task with such a config, and cleanup logs an error and keeps
`openclaw.json`, `openclaw.json.last-good` and `openclaw.json.bak` as they are.
During cleanup, `ce-runner` preserves user `tools.*` settings while restoring
`tools.profile` to `"coding"`, validates `claweval-*` agent directory IDs before
removing directories, preserves existing directory links during bulk cleanup,
and retains the agent directory and any directory links needed to reach an
unarchived session transcript.
It also runs the script against the active OpenClaw config path before each
task; if the script fails for another reason, the log shows a warning and the
task continues without the ClawEval defaults. When `ce_runner.tool_injector`
invokes the `openclaw` CLI (`openclaw agents add` and its MCP CLI helpers), it
pins `OPENCLAW_CONFIG`, `OPENCLAW_CONFIG_PATH`, and `OPENCLAW_STATE_DIR` to the
absolute resolved config path and its parent state directory while clearing
inherited `OPENCLAW_HOME` and `OPENCLAW_PROFILE` so custom-profile runs do not
inherit stale profile environment variables or write into `~/.openclaw`.
Similarly, `ce_runner.infra` (`stop_gateway()` and `restart_gateway()`, with
`ce_runner.batch_runner` forwarding the resolved config path to
`stop_gateway()`) pins `OPENCLAW_CONFIG`, `OPENCLAW_CONFIG_PATH`, and
`OPENCLAW_STATE_DIR` to the absolute resolved config path and parent state
directory while clearing inherited `OPENCLAW_HOME` and `OPENCLAW_PROFILE`, and
`ce_runner.agent` (`_agent_cli()`, including its `E2BIG` fallback paths) pins
those paths while clearing inherited `OPENCLAW_HOME`, without mutating the
parent process environment. Likewise, `ce_runner.preflight`
(`check_openclaw_plugins()` and `run_preflight_checks()`, both accepting an
optional `config_path`) pins `OPENCLAW_CONFIG`, `OPENCLAW_CONFIG_PATH`, and
`OPENCLAW_STATE_DIR` to the absolute resolved config path and parent state
directory while clearing inherited `OPENCLAW_HOME` and `OPENCLAW_PROFILE` when
`env` is not explicitly supplied, and reports an invalid config path without
spawning `openclaw`. When resolving runtime OpenClaw
config, session, or shared CLI paths in `ce_runner._common`, `ce_runner.infra`,
and `ce_runner.skill_generator`, explicit blank paths, Unicode `Cc` control
characters (including tabs, newlines, and `U+0085`, checked before blank
fallback), trailing platform path separators, directories, broken symlinks,
non-regular files, non-directory ancestors, and leading `~` / default-home
fallback under a blank, control-containing, or unavailable home directory are
rejected before gateway probes, subprocesses, directory creation, or
config/backup writes, while literal spaces are preserved and `./~/...` (plus
Windows `~user` and POSIX `~\...`) paths stay anchored under the current
directory. Likewise,
`ce_runner.tool_injector`, `ce_runner.parallel`, and `ce_runner.sandbox` validate
`config_path` (including `OPENCLAW_CONFIG` and default `~/.openclaw/openclaw.json`),
`task_yaml`/`task_yamls`, `task_dir`, `trace_path`, `trace_dir`, and
`preserve_session_file` before disk I/O, subprocesses, HTTP calls, or container
startup: leading `~` expands only when a non-blank, control-free home directory
is available, `./~/...` (plus Windows `~user` and POSIX `~\...`) stays anchored
to the current directory, literal spaces and missing output file paths are
allowed, and blank explicit paths, Unicode `Cc` control characters (including
tabs, checked before blank fallbacks), Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`, case-insensitive with or without an extension) in the final component, final components ending with a dot, trailing platform separators,
directory-only file syntax, directory/file type mismatches, non-regular files,
non-directory ancestors, and existing broken symlinks are rejected. As fallback
exceptions, an empty `preserve_session_file` (`""`) still skips session
preservation (like `None`, whereas whitespace-only `preserve_session_file` is
rejected), and an empty or ASCII-space-only `OPENCLAW_CONFIG` still falls back
to `~/.openclaw/openclaw.json`. The same
path validation rules apply to `ce_runner.pipeline`
(`archive_session_alongside_trace` and `phase_convert`),
`ce_runner.mcp_mock_services` (`MockServiceManager` and `--task-yaml`),
`ce_runner.mcp_sandbox_tools` (`--task-yaml`), and `scripts/debug_task.py`
(`OPENCLAW_CONFIG` resolution and `verify_mcp_tools`) before creating archive
directories, reading YAML files, or starting gateway checks or MCP bridges:
Unicode `Cc` control characters are rejected ahead of blank/empty fallbacks,
while `None`/`""` remain no-op fallbacks for `session_file` in
`archive_session_alongside_trace` and `audit_data_path` in `phase_convert`,
an omitted or missing regular `--task-yaml` in `mcp_sandbox_tools` still falls
back to `"sandbox"` (whereas existing broken symlinks are rejected), and an
empty or ASCII-space-only `OPENCLAW_CONFIG` environment variable in
`scripts/debug_task.py` falls back to `~/.openclaw/openclaw.json`.
`OPENCLAW_CONFIG` and `OPENCLAW_SESSIONS_DIR` fall back to `~/.openclaw/...`
only when unset, empty, or ASCII spaces (control-whitespace-only values such as
`\n`, `\r`, `\t`, or `\x85` are rejected instead of falling back to the default
path), and both `ce-runner run` (including multimodal gateway requests) and
`ce-runner batch` read the resolved OpenClaw config as UTF-8. During cleanup,
orphan-agent reaping matches parsed `openclaw agent`
invocations (including `env` and `node` / `--eval ... --` launchers) carrying a
non-blank marker as well as MCP bridge processes, while sparing `openclaw
gateway` and unrelated host tools, editors, or test runners; mock-service
cleanup (`cleanup_mock_services()`) similarly parses `uvicorn`, `gunicorn`,
`python -m uvicorn`/`gunicorn`, POSIX shell (`-o`/`+o`), and Python
(`--check-hash-based-pycs` and clustered `-W`/`-X`/`-m`) options, unwrapping
`env`, `_service_exec.py`, and `-m ce_runner._service_exec`, so option-bearing
mock workers are reaped while unrelated processes whose option values or inline
`-c` shell scripts mention `mock_services` are spared; gateway stop
timeouts or command errors log a warning so chunk teardown still completes, and
gateway restart timeouts or subprocess/OS errors log an `[ERROR]` and return
`False` without polling `/health` so chunk startup diagnostics run and
post-batch cleanup still publishes `batch_summary.json`.

`scripts/check_openclaw_env.py --fix` also keeps these three files unchanged if
it would have to rewrite such a config. It still cleans up leftover processes,
containers and directories, then exits with 2. Without `--fix`, the script only
reads the config and accepts such a file. Its mock-service process check reads
untruncated `ps -ww -eo pid,ppid,args` command lines, parses `uvicorn`,
`gunicorn`, `python -m uvicorn`/`gunicorn`, POSIX shell (`-o`/`+o`), and Python
(`--check-hash-based-pycs`) options to match only the actual `mock_services`
invocation target (including `_service_exec.py`, `python -m
ce_runner._service_exec`, and `env` wrappers), and spares
unrelated servers whose option values (such as `--log-config`, `--chdir`,
`--access-logfile`, or `--env-file`) mention `mock_services`, as well as PID 1,
the script's own ancestor chain, `mcp_mock_services` bridges, and non-target
host tools (such as `grep`, `rg`, editors, `git`, and `pytest`/`unittest`).
When fixing, it signals each matched worker together with its descendants and
uses an isolated process group only when every member is a target; groups shared
with an unrelated process or ancestor are signaled per PID instead. See the
[process cleanup contract](references/openclaw-process-cleanup-contract.md).

Both `scripts/setup_env.py` and `scripts/check_openclaw_env.py` reject a blank
or whitespace-only `--config` / `-c` value, Unicode `Cc` control characters
(checked before blank checks and before `$OPENCLAW_CONFIG` fallback), trailing
platform path separators, directory-only syntax (`.`, `..`, `~`, `*/.`, `*/..`,
bare POSIX `~user`), directory, broken-symlink, non-regular-file, symlink-loop
(`ELOOP`), or non-directory-ancestor `--config` targets, and `~/...` or default
config resolution when the home directory is blank, control-containing
(including `HOMEDRIVE` on Windows `HOMEPATH` fallback), or unavailable (exit
status 2 before setup, probing, or cleanup). Omit `--config` to use
`$OPENCLAW_CONFIG` (preserving literal spaces) or `~/.openclaw/openclaw.json`;
literal `./~/...` (plus Windows `~user` and POSIX `~\...`) paths stay anchored
to the current directory instead of expanding into `$HOME`.

When `scripts/setup_env.py` invokes `openclaw` gateway or plugin-doctor commands
(including under `--check`), it pins `OPENCLAW_CONFIG`, `OPENCLAW_CONFIG_PATH`,
and `OPENCLAW_STATE_DIR` to the absolute resolved config path and its parent
state directory and clears any inherited `OPENCLAW_HOME` and `OPENCLAW_PROFILE`;
its localhost gateway `/health` probe also bypasses ambient HTTP/SOCKS proxy
environment variables.

### Running a unit test without a gateway

From `benchmark/claweval-runner`, this task-inventory test uses temporary task
files and does not need Docker, a model, or an OpenClaw gateway:

```bash
uv run pytest --noconftest -q tests/test_task_metadata_comments.py
```

Selecting one test file without `--noconftest` still loads the runner's session
fixture. On teardown it cleans up ClawEval services and configuration and
attempts to restart the gateway. Use `--noconftest` only for tests that do not
depend on those fixtures. Run integration tests with the fixtures enabled in a
dedicated evaluation environment, not against a shared gateway.

## Model Configuration

```bash
# Re-run with a new key any time
uv run python scripts/configure_model.py --api-key sk-xxx \
  --base-url https://api.provider.com/v1 --model-id your-model

# Or via environment
export MODEL_API_KEY=sk-xxx MODEL_BASE_URL=https://api.example.com/v1 MODEL_ID=gpt-4o
uv run python scripts/configure_model.py --non-interactive
```

For a multi-file update, the script stages the original files it might
need to restore before writing any changes. Leave space beside the configs
for those copies. If a later save runs out of space, rollback uses a rename.
If even that fails, the error names the private `.restore` copy. Recover the
original from that path before retrying. Treat it as a config containing
credentials.

Model probe output, batch logs, and grader logs show base URLs with embedded
userinfo credentials masked as `***@host`. A URL such as
`https://user:secret@example.com/v1` is printed as
`https://***@example.com/v1`, including when it appears in a failed probe.

When `--base-url`, `--model-id`, or `--judge-model-id` is omitted (or blank), `scripts/configure_model.py` falls back to `MODEL_BASE_URL`, `MODEL_ID`, and `JUDGE_MODEL_ID` before using the static defaults; explicit CLI flags take precedence. With `--non-interactive`, the script never prompts and also reads the key from `MODEL_API_KEY`.
`--config-dir` rejects blank values, Unicode `Cc` control characters, existing non-directory paths, non-directory ancestors, and leading `~` paths when no non-blank, control-free home directory is available before prompting or writing, while preserving literal spaces and `./~/...` paths.

When you run `python scripts/setup_env.py --check`, keep `claw-eval/config.yaml`
in place. For missing or blank fields, the check uses `MODEL_API_KEY`,
`MODEL_BASE_URL` and `MODEL_ID` for the model, and `JUDGE_API_KEY`,
`JUDGE_BASE_URL` and `JUDGE_MODEL_ID` for the judge. A whitespace-only
environment value cannot satisfy a missing field.

If several config names in the directory are symlinks to the same file, for
example `config_general.yaml -> config.yaml`, the script updates that file once
and writes every role that any of the names needs, including `user_agent_model`.

If a config repeats a key within one mapping, the script exits with an error that
gives the line and leaves all config files unchanged. Overriding a key inherited
through `<<` is still allowed.

Updating model settings preserves the digits of existing YAML floats. For
example, rotating a key leaves `temperature: 0.1234567890123456789` intact.
The runtime still uses its usual numeric precision when reading the file.

## Usage

All commands below assume `uv run` (project venv is auto-resolved).

The runner currently uses the MCP SDK 1.x FastMCP interfaces. Its dependency
range excludes SDK 2.x until those server interfaces are migrated; fresh installs
and lock updates therefore stay on the supported 1.x line.

Task definitions and nonempty config YAML must contain a mapping at the root.
Lists and scalars are rejected with the offending filename. An empty optional
config still allows environment-based settings; an empty task definition is invalid.

> **`--config` is required unless the model/judge env vars are exported.** `run`/`batch` do **not** auto-load `claw-eval/config.yaml`; pass `--config claw-eval/config.yaml` (written by `scripts/configure_model.py`), or export `MODEL_API_KEY`/`MODEL_BASE_URL`/`MODEL_ID` and `JUDGE_API_KEY`/`JUDGE_BASE_URL`/`JUDGE_MODEL_ID`. When `--config` is passed, surrounding whitespace is trimmed and `~` is expanded; blank values, directories, and unreadable or malformed YAML files fail cleanly before task or gateway setup. Surrounding whitespace is also trimmed from `model`, `judge`, and `user_agent_model` values and their environment fallbacks; whitespace-only values are treated as unset so valid fallbacks apply and missing credentials fail fast before task setup.

```bash
# Single task
uv run ce-runner run claw-eval/tasks/T001zh_email_triage --config claw-eval/config.yaml

# Batch
uv run ce-runner batch --prefix T --range 1-10 --parallel 5 --config claw-eval/config.yaml
uv run ce-runner batch --prefix T --range 1-5 --trials 3 --parallel 5 --config claw-eval/config.yaml
uv run ce-runner batch --tag general --parallel 4 --config claw-eval/config.yaml
uv run ce-runner batch --tasks-file tasks.txt --parallel 4 --config claw-eval/config.yaml
uv run ce-runner batch --tasks-string T001zh_email_triage,T002zh_calendar --parallel 4 --config claw-eval/config.yaml
uv run ce-runner batch --prefix M --range 1-10:2 --parallel 3 --config claw-eval/config.yaml   # every 2nd M task
uv run ce-runner batch --prefix T --range 1-10 --resume-from traces/openclaw_20261215_120000 --config claw-eval/config.yaml
uv run ce-runner batch --prefix T --range 1-10 --resume-from traces/openclaw_20261215_120000 --retry-failed --config claw-eval/config.yaml
```

Preview batch selection before evaluation with `ce-runner batch --dry-run
--prefix T --range 1-10 --trials 3`. It prints the selected task directory names
and requested run count, using the same selectors as a normal batch. This mode
needs no model/judge credentials or running gateway and creates no trace outputs.
Selection errors still fail; runtime preflight and fixture checks run during evaluation.

For machine-readable task inventories, `python scripts/list_tasks.py --format json`
and `--format names` validate every selected directory name as UTF-8 before writing
any output. An unrepresentable name reports the diagnostic and exits with status 2
without emitting a partial inventory, so a batch cannot silently select a different
set of tasks. This user-visible behavior is covered by the verified fix in commit
[`d421cda`](https://github.com/gracelei1001-beep/ANOLISA/commit/d421cda75c7ae0a89d47af7f7f68317c9c4f4f0b5).

### Task Types

ce-runner supports three task prefixes with different execution modes:

| Prefix | Mode | Description |
|--------|------|-------------|
| T | General | Mock services + sandbox container; standard tool-use evaluation |
| M | Multimodal | HTTP API first turn (image/video attachments) + sandbox container |
| C | User Agent | Multi-round agent ↔ UserAgent dialogue loop |

During sandbox environment snapshot capture (`ce_runner.sandbox`), trailing
slashes on `sandbox_url` are normalized before calling `/exec`, `/glob`, and
`/read`, malformed command or file entries are rejected without issuing invalid
HTTP requests, and HTTP 200 `/glob` payloads reporting an `error` or
`status == "error"` are recorded as capture failures instead of empty matches.
When persisting snapshots, symlink snapshot directories and symlink artifact
targets are rejected, extracted binary basenames are sanitized against control
characters and Windows reserved device names, base64 payloads are strictly
validated (`validate=True`), and extracted files are written atomically. On
container startup failure or teardown, initialized runner resources exposing
`.close()` are released without masking the primary error. After trace
conversion succeeds, `convert_and_grade_sandbox()` preserves `trace_file` even
if grading later raises (provided the converted trace file itself has not been
replaced or tampered with).

The converter records a `media_load` event for each image with nonempty
base64 data in the initial user prompt. It uses the recorded bytes for the
size and SHA-256. Attachment paths alone and images in later turns do not
count. Skipped and failed image loads remain in native traces for diagnosis
but receive no image credit. Reconvert the original OpenClaw session
before regrading. Regrading an old trace alone cannot restore these events.

For an image prompt, the runner checks the gateway response before accepting
the session. A top-level error or a stream ending before `[DONE]` fails the
trial even under HTTP 200. If a streamed or JSON reply reports `finish_reason`
of `length` or `content_filter`, the runner reports `http_stream_incomplete`
even if `[DONE]` follows. The grader skips these failed trials.

If the OS rejects the CLI argument list before launch (`E2BIG`), the
runner passes the full text through a private temporary file. It keeps
the same agent, session, timeout and `--thinking high` for the first turn
and follow-ups. It removes the file when the CLI finishes. A turn that
already started is never replayed.

This requires `openclaw agent --message-file` or the standard npm
installation of OpenClaw 2026.4.22. For that release, Node reads the
file into the CLI's `--message` argument after process creation.
The CLI and gateway still enforce their own input limits. Image
prompts continue to use HTTP.

Each CLI turn runs in its own process group. On POSIX systems with
non-reaping `waitid(..., WNOWAIT)`, the runner retains child ownership until
final process-group `SIGKILL` completes on normal exit, timeout, or
interruption, then reaps the CLI process afterward so no signal is ever sent
after ownership ends.

When `ce_runner.sandbox.execute_task_sandbox()` runs with an explicit
`config_path`, it forwards the resolved active config path into
`ce_runner.agent` (`run_agent()` and `run_agent_with_user_agent()`, including
multimodal first turns and UserAgent continuation turns) so CLI environment
pinning, gateway port/token lookup, and `agents/<id>/sessions` discovery all
stay pinned to the isolated OpenClaw profile instead of `~/.openclaw`.

On the first turn, the runner looks for a transcript created or updated during
the request. If neither the CLI nor the image gateway writes one, the trial
reports `session_file_missing` and skips grading. An unchanged transcript from
an earlier trial cannot supply the answer.

For an image request, two different session IDs for the same agent can
share the latest `updatedAt` in `sessions.json`. The runner waits for an
index update to resolve the tie. If it persists, the trial reports
`session_file_missing` and skips grading. Multiple keys naming the same
session are allowed.

If only a headerless transcript was appended to, the runner checks the
index from both before and after the request. A file named for another
indexed session cannot supply the answer for a new ID. A single legacy
append with no conflicting entry can still be used.

For CLI turns, a transcript header with a different session ID rules out
that file. A custom filename is supported when one changed transcript
has the expected ID. If the CLI returns no ID or the transcript has no
header, the first turn can still use a single unambiguous fallback.
On `session_file_missing`, check the session ID and retry the trial.
Choose a portable ID such as `run-42`. The runner rejects Windows device
names on every host, including names with an extension such as `NUL.turn`.

Follow-up turns use the OpenClaw session returned by the preceding turn. This
also applies when an image prompt opens an HTTP session with a gateway-generated
ID. Each follow-up must create or update the transcript for the returned
ID (or the requested ID if none is returned). A missing or unchanged
transcript stops the dialogue with `session_file_missing` before grading.
The runner never substitutes another recently written file on a follow-up.

On initial and follow-up CLI turns, OpenClaw can report a length limit,
abort, error or pending tool call in its JSON result even when the process
exits with code zero. The runner skips grading and reports `cli_turn_length`,
`cli_turn_aborted`, `cli_turn_error` or `cli_turn_toolUse` respectively.
Diagnostic lines around the JSON reply do not hide
its outcome or session ID. If the CLI emits no usable JSON, the runner
still checks the transcript for changes.

If the simulated user's response ends with `finish_reason` set to
`length` or `content_filter`, ClawEval reports `user_agent_llm_incomplete`
and skips grading. It neither forwards the partial reply nor accepts a
`[DONE]` marker in that reply. Each UserAgent LLM request uses a bounded
per-request timeout (`CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S`, default `60`s)
with SDK-level retries disabled (`max_retries=0`) so only the runner's
outer retry loop governs retries; an empty or missing `choices` or
`message` payload fails immediately with `user_agent_llm_empty_response`
without retrying. Use `--retry-failed` when resuming the batch.

When an older session record contains a message object without a top-level
`type`, the dialogue reader and trace converter treat it as a message, just
as the token audit does. A failed reply or an unanswered follow-up prevents
the converter from saving an earlier draft as the final answer. Explicit
event types still take precedence, so a custom event quoting a reply adds
no turn.

OpenClaw can shorten a tool result by appending a replacement branch to the
session file. ClawEval follows `parentId` from the last entry back to the
root before reading the dialogue, grading tool calls or comparing token
counts. A copied reply counts once. A retry on the active branch still counts
separately. These totals describe the active transcript, not provider billing.
Flat sessions without parent links keep their previous behavior. If links
are broken or entry IDs repeat, conversion stops before replacing the trace.
Use the original complete session file to retry.

For C tasks and `scripts/prompt_task.py`, ClawEval compares user and assistant
timestamps before selecting a reply, checking for pending tool calls or
building the simulated user's history. If a row has no timestamp, the
runner also accepts Unix milliseconds in `message.timestamp`. A timestamp
on the row takes precedence. Equal timestamps keep file order.
If any of these messages lacks a usable timestamp, the readers use file
order for the whole dialogue. A new user prompt clears the previous answer
until the assistant replies.
In `scripts/prompt_task.py`, empty or whitespace-only text cannot answer a
prompt or replace an answer in the same turn. A failed `stopReason` still
clears the answer, even on a blank message. With no answer, the script
prints `[no response]` and exits with status 1.

A session header after a message or a second header, even with the same ID,
invalidates the dialogue. The prompt reader returns no reply and the simulated
user receives no history from the combined file.

In a live C task, a transcript with no assistant reply to the latest user
message stops the trial with `dialogue_reply_missing`. Empty, whitespace-only
and thinking-only assistant messages do not answer a prompt or replace a
visible reply or pending tool call in the same turn. The runner checks
the first turn and each follow-up, including the last allowed round.
It skips grading so `--retry-failed` can rerun the trial.
A metadata update or a copy under a new session ID cannot complete
a follow-up if the visible conversation is unchanged. The same answer
to a newly recorded question still counts as a reply.

If the latest assistant reply in the transcript ends with `stopReason`
`length`, `error`, `aborted` or `toolUse`, the live dialogue stops before
another simulated user turn. A pending tool request can include text
even if there is no tool call block. Retry the trial on
`dialogue_turn_length`, `dialogue_turn_error`, `dialogue_turn_aborted`
or `dialogue_turn_toolUse`.
`scripts/prompt_task.py` reports no response for that turn. A later
successful reply already in the transcript still counts.

For C tasks, `trace_end.user_agent_rounds` counts replies sent to OpenClaw.
`user_agent_max_rounds` records the configured limit (default 8), and
`user_agent_done` is true only when the simulated user explicitly ends the
dialogue. Reaching the limit leaves it false. Offline conversion counts
recorded `[user_agent]` replies. The transcript alone cannot establish
completion because the runner consumes the final `[DONE]` signal locally.

### Key Options

| Option | Default | Description |
|---|---|---|
| `--config` | — | Path to config YAML file (e.g. `claw-eval/config.yaml`; trimmed, `~`-expanded, non-blank) with `model`/`judge` sections. Required unless the model/judge env vars are exported. |
| `--parallel N` | 4 | Number of parallel agent workers |
| `--trials N` | 1 | Trials per task (for pass@k) |
| `--timeout N` | 600 | Agent timeout in seconds |
| `--sandbox-image` | `claw-eval-agent:latest` | Docker image for sandbox (when supplied, must be non-blank with no whitespace, control characters, or leading `-`; validated along with `run_id`, ports, `mem_limit`, and finite positive `cpu_limit` before `--dry-run`, config writes, or container startup) |
| `--tasks-file` | — | UTF-8 file (optional BOM) with exact task directory names (one per line; path is trimmed, `~`-expanded, and must be a file) |
| `--tasks-string` | — | Comma-separated exact single-segment task directory names under `--tasks-dir` (mutually exclusive with `--tasks-file`) |
| `--filter` | — | Case-insensitive substring match on task directory name; parent paths are ignored |
| `--grade-parallel` | min(parallel,2) | Parallel workers for LLM judge grading |
| `--chunk-size` | 4 | Tasks per chunk (controls peak memory; auto-raised to --parallel) |
| `--trace-prefix` | `openclaw` | Single-segment prefix for trace directory name under `claw-eval/traces/` (trimmed; no blanks, path separators, drive prefixes, control characters, or leading dots) |
| `--skip-preflight` | false | Skip openclaw plugins + docker pre-flight checks |
| `--dry-run` | false | Preview selected batch tasks and requested trial count |
| `--resume-from DIR` | — | Resume unfinished tasks/trials inside an existing trace directory (reads `batch_checkpoint.json` or legacy `batch_results.json`). Validated before task discovery and `--dry-run`: expands leading `~` (requires an available non-blank, control-free home directory including `HOMEDRIVE` on Windows `HOMEPATH` fallback, rejecting unknown POSIX `~user`), preserves literal leading/trailing spaces and anchors `./~/...`, Windows `~user`, and POSIX `~\...` to cwd, and rejects Unicode `Cc` control characters (checked before blank checks), blank values, missing paths, files, symlink loops (`ELOOP`), and non-directory ancestors. Include every task selected in the checkpoint or listed in the legacy results, even if a worker failed before its first trial. You can reorder tasks or add more. When `selected_tasks` is nonempty, each saved trial must belong to that original selection. |
| `--retry-failed` | false | Requires `--resume-from DIR` (validated before task discovery, including `--dry-run`); validates, deduplicates, and selects retained trials before copying their records, then re-runs errored and unattempted trials |

A checkpoint entry's `web_real_warned` must be a boolean when present.
Older entries without it can still recover search warnings from matching
trials in `batch_results.json`.

Trial `task_score` values and single-trial dimension scores must be finite
numbers between 0 and 1. Resume rejects out-of-range recorded values before
pending trials, and batch aggregation rejects out-of-range fresh scores before
publishing reports. The retained wall-time total must also stay finite; resume
stops before pending trials if it overflows, and final summary publication
rejects an overflowing wall-time total.

During `--retry-failed`, errored trials selected for retry are discarded after
validation and do not need to be deep-copied. This lets a recoverable batch
continue when discarded metadata is unusually deeply nested. Retained trials
are copied after selection so their evidence can be relocated safely. If a
retained record cannot be copied, resume stops with the source filename, task
ID, and trial number so the input can be repaired before retrying.

Omit all selectors to run the full batch. If supplied, `--tasks-dir`, `--tasks-file`,
`--tasks-string`, `--prefix`, `--filter`, `--tag` and `--range` reject Unicode
`Cc` control characters ahead of blank checks and must contain at least one
non-whitespace character, including in dry runs.
`--tag` requires an exact, case-sensitive match in the YAML `tags` list.
Leading and trailing whitespace count as part of the tag.
For `--tasks-file` and `--tasks-string`, every named directory must contain
`task.yaml`. If any are missing, the command lists the missing names and
exits before setup instead of running or previewing a smaller batch.
`--tasks-dir` and `--tasks-file` preserve literal spaces and expand `~` when
home is available (anchoring `./~/...`, Windows `~user`, and POSIX `~\...`
under `cwd`); `--tasks-dir` validates an existing directory (rejecting broken
symlinks, non-directories, non-directory ancestors, and `ELOOP` symlink loops,
and `preflight.find_missing_fixtures_in_tasks_dir` applies the same `tasks_dir`
and control-character fixture checks); `--tasks-file` reads UTF-8 (with optional
BOM) and rejects directories, and exact names must be single directory names
whose resolved task directory and `task.yaml` stay within `--tasks-dir` (no path
separators, `.`/`..`, or symlink escapes).

To look up a position for `ce-runner batch --range N-N`, run
`python scripts/task_index_map.py` with the same task directory and prefix.
Both commands skip entries whose directory or `task.yaml` resolves outside
the task tree. Use `--dry-run` to preview additional tag or name filters.

Execution limits (`--timeout`, `--parallel`, `--chunk-size`, and `--trials`)
must be positive integers. `--grade-parallel` accepts zero for automatic worker
selection or a positive worker count. `--trace-prefix` must be a non-blank
single directory name prefix without path separators, drive prefixes, control
characters, or a leading dot so trace outputs stay under `claw-eval/traces/`.
Invalid limits or trace prefixes fail before evaluation setup.
Both `ce-runner run <task_dir>` and the legacy `ce-runner <task_dir>` accept
the same `--timeout` values and use the same default. Task path arguments
preserve literal spaces, expand `~` (anchoring `./~/...`, Windows `~user`, and
POSIX `~\...` under `cwd`), reject blank values, Unicode `Cc` control
characters, broken symlinks, non-regular files, and `ELOOP` symlink loops,
require a regular `task.yaml` file rather than falling back to the current
directory, and validate `OPENCLAW_CONFIG` before creating a trace directory.

Runtime environment overrides `CE_RUNNER_HTTP_INACTIVITY_S` (default `120`,
finite positive seconds up to `1000000`), `CE_RUNNER_HTTP_MAX_RETRIES` (default
`5`, integer `>= 0`), `CE_RUNNER_SWEEP_INTERVAL` (default `60`, finite
positive seconds up to `1000000`), `CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S`
(default `60`, finite positive seconds up to `1000000`, bounding each
UserAgent LLM request with SDK `max_retries=0`), and `CE_RUNNER_GRADE_TIMEOUT`
(default `600`, finite positive seconds up to `1000000`, bounding
`phase_grade()` alongside the `120`s `phase_convert()` timeout) use their
defaults when unset or blank; non-numeric, non-positive, non-finite, or
out-of-range values log a warning and fall back to the default.

## Output

If a single task finishes the agent run but grader setup, snapshot capture
or sandbox shutdown is interrupted, check the logged session path. The runner
also saves the raw answer when grader uploads or snapshot writes fail. Look
under `sessions/` in the trace directory. If the archive cannot be written,
copy the original JSONL from the agent directory before rerunning the task.

If conversion fails or you interrupt it after a single `ce-runner run` task
finishes, the runner prints the path to the original session JSONL. Copy it
before running the task again. You can inspect the answer or retry conversion
without repeating the agent run. No grade is produced for a failed conversion.

Single and batch inputs must declare nonempty, single-segment `task_id` values
without leading/trailing whitespace, path separators, drive/colon prefixes,
control characters, or leading dots; batch runs also require each task YAML and
`task_id` to be unique. Duplicate selections (including directory aliases),
invalid or path-escaping IDs, and unreadable or malformed task YAMLs fail before
trace directory creation, gateway checks, or worker setup. Use `--trials` to
execute a task repeatedly.

Before each batch trial, every declared `reset_endpoint` must return HTTP 2xx.
If a reset fails, the runner records a trial error in `batch_results.json`
and skips the agent and grader for that trial. Later trials attempt their own
resets. This prevents a previous trial's actions from earning credit again.

Single and batch runs stop before calling the agent if the sandbox receives
only some or none of the declared `sandbox_files` (or `environment.fixtures`
when the list is empty). Incomplete `sandbox_grader_files` uploads after the
agent runs stop the trial before grading. The error names the affected list
and shows the upload count. After fixing the transfer, use
`--resume-from DIR --retry-failed` to retry failed batch trials.

ClawEval rejects sandbox replies with duplicate JSON keys, non-finite
numbers, lone UTF-8 surrogates or decimals that would change value when saved.
Check the container response before retrying. Snapshot writes reject non-finite
numbers and lone UTF-8 surrogates before creating the snapshot directory or
replacing the JSON file. Audit snapshots use the same atomic UTF-8 JSON write
and reject unencodable text before touching the output path. Phase 2 also
checks both batch artifacts for non-finite numbers, including fields outside
the scores.

A sandbox timeout returns `exit_code: -1` even under HTTP 200. If a command
in `env_snapshot_commands` times out, is terminated by a signal (negative
return code) or loses its response, the grader leaves the trace unchanged
and reports the command number in its log. Check `env_snapshot.json` for the
error. Once the sandbox recovers, use `--resume-from DIR --retry-failed`
to rerun affected batch trials. A completed command with a nonzero exit
status still goes to the task grader.

For the pinned recovery, migration, encoder and packet decoder tasks, the
injected Python verifier writes a JSON report even when the agent output
is missing. If the report is absent or unreadable, grading stops before
replacing any previous score. Check the verifier's stdout and stderr in
`env_snapshot.json`. Restore the matching snapshot for a regrade or
retry the trial. A valid report with zero correct results still counts.

Video tasks such as M097 request JSON format and stream metadata from
`ffprobe`. If the tool cannot run or the report is incomplete, grading
stops before replacing the score. Check the command in `env_snapshot.json`,
restore `ffprobe` in the sandbox and retry the trial. A missing or invalid
clip still goes to the grader when the probe exits with 1 and returns
an empty JSON object.

For `env_snapshot_files`, a failed request or unreadable response from
`/glob` or `/read` leaves the trace ungraded. Look for `capture_failed` in
`env_snapshot.json` and retry with `--resume-from DIR --retry-failed`.
An empty match list or a completed read reporting a missing file still
goes to the task grader.

M089, M092, M095 and M098 also need the PNGs listed in
`sandbox_grader_files`. The runner captures them after the agent finishes.
Use UTF-8 filenames. The runner skips names with lone surrogate code points.
If a reference is missing, truncated or has a bad PNG chunk checksum,
grading stops before contacting the judge and preserves any previous score.
Retry the trial if the old snapshot lacks these images. Missing agent
outputs still go to the task grader.

For webpage tasks using `take_recording.py`, only the numbered frames
reported by the recorder go to the visual judge. Preview images stay in
the saved snapshot. A page that fails to load still reaches the grader
without frames when the recorder exits with code 1 and reports the page
error. If the recorder cannot start, cannot write frames or exits without
a valid failure report, grading stops and keeps the previous grade.
Check the command's stderr in `env_snapshot.json`, the Python and
Playwright installation, Chromium and the frame directory before retrying.
If a successful recording lacks a readable report or a reported frame,
restore the complete snapshot or retry the trial. The previous grade is kept.

For subtitle checks such as M093, FFmpeg can write fewer PNGs than the
task lists. Grading uses the final FFmpeg count and ignores leftover
frames from earlier previews. A confirmed missing or invalid input
supplies no sample frames. Other FFmpeg failures, including output
write errors, stop grading and keep the previous score. The same
applies if a successful run lacks a final count, or a reported PNG is
missing, truncated or has a bad chunk checksum.
Check the command output in `env_snapshot.json` and retry the trial,
or regrade from a complete snapshot. The saved files are unchanged.

For visual comparisons such as M084–M086, the reference image comes from
`local_grader_files` on the host. If the comparison lacks that image, the
runner stops before sending the candidate to the judge and preserves any
previous score. Restore the host file and retry with a fresh snapshot.
Tasks that use a reference-free rubric still accept candidate images alone.

Keep one trial per JSONL file when grading or regrading. The grader rejects
multiple starts, conflicting trace IDs and evidence outside the trial before
running the judge. It leaves the file and any existing scores unchanged.

```
claw-eval/traces/openclaw_<YY-MM-DD-HH-MM>-<unique-suffix>/
├── <task_id>_xxxx.jsonl   # Converted trace
├── batch_checkpoint.json  # Resume state
├── batch_results.json     # Per-trial results
├── session_map.json       # Trace and session links
└── batch_summary.json     # Aggregate summary
```

After grading each chunk, the runner replaces the checkpoint, results and
session map one file at a time. If the last chunk saved all three files,
only the summary remains to be written. The checkpoint's `updated_at`
records the save time, which can precede worker cleanup. If that save
failed or a resume had no work left, the runner writes all three files
before publishing the summary.

Completed grading futures notify the chunk collector instead of being polled
on a fixed interval. A finished grade wakes the collector immediately so the
chunk checkpoint can be written as soon as the last grade returns, while
pending grades retain their task, trial and timer metadata for error handling,
pool shutdown and emergency recovery.

In `batch_results.json`, `task_name` and `difficulty` preserve strings and
use `""` for missing or non-string values. Quote dates such as `"2026-12-20"`
in `task.yaml` to keep them as text. Resume checks still use the full parsed
task definition.

The grading CLI and batch workers load task graders with a fresh Python
bytecode cache. A same-size edit within one second can otherwise leave
a passing grade from the old source. Existing caches are left intact.
Regrade affected traces from the intended source in a new run. Direct
Python calls to `grade_trace` use the caller's cache settings.

Before setting up each chunk, the runner checks its queued tasks against
the parsed definitions selected at batch start. If a task ID or prompt
changed, restore the original `task.yaml` and resume from the checkpoint
to keep completed grades. Comments and YAML formatting may change.

Each grading worker checks the selected task definition again when it
takes a queued trial. If the parsed `task.yaml` changed while waiting,
the runner keeps the saved session and records a trial error. Restore
the original file and use `--resume-from DIR --retry-failed` to retry it.
Conversion and grading read the same temporary copy of the verified
definition. Edits between those steps cannot change the trial's rubric.
Grader lookup and relative file paths still use the original directory.

Before reusing a trial, the runner compares the parsed `task.yaml` and the
selected `grader.py` with their SHA-256 digests in `batch_checkpoint.json`.
Moving the task or editing YAML comments is fine. A change to any byte of
the grader requires restoring the original file or starting a new batch.
This also applies to successful trials retained by `--retry-failed`. Tasks
with no retained trials can use a new grader.

The order of fields in a tool's `input_schema.properties` determines how
MCPorter binds positional arguments. Changing that order after selection
stops queued work from using a different signature. To reuse a grade that
records the order, restore the original order or start a new batch.
Older grades without this information remain readable. Check their tool
definitions manually. Resuming does not assign a new order to those grades.

For tasks that inherit a grader through `load_peer_grader`, the grading
command and batch workers look for the peer in the selected tasks directory.
For example, when copying T044 to a custom `--tasks-dir`, copy its T043zh
sibling there as well. A missing sibling stops grading. Batch workers
reject a loader override pointing to a different directory before loading
that peer. The checkpoint follows literal task IDs in `load_peer_grader`
calls through the selected siblings. If a custom variant inherits from
another variant, keep the whole chain together. Start a new batch for
indirect dependencies that earlier checkpoints did not record. Dynamic
task IDs and arbitrary Python imports are outside this check.
Direct grading without a batch digest still honors an explicit directory.

Start a fresh batch for peer-graded tasks with older grader digests.
Those runs could have executed a different copy of the peer. Standalone
grader digests are unchanged.

The runner also checks the contents of files listed under
`prompt.attachments` at selection and during execution. Restoring a
missing attachment changes the input just as editing or removing one
does. To reuse a trial, restore the original files or start a new batch.
If all trials for a task are discarded by `--retry-failed`, the next
attempt can use new files.

Checkpoints record the contents of `sandbox_files` by digest, using
`environment.fixtures` when that list is empty. The runner checks the
files again before upload. To retain any completed grade, including a
failing one, restore the original inputs or start a new batch. If older
results lack these digests, start a new batch for tasks with sandbox
inputs. A retry retaining no grades can use newly downloaded files.

Batch checkpoints also record the contents of regular files named by
`tasks/...` values in `services[].env`, such as `NOTES_FIXTURES`. Workers
recheck these inputs before running and before handing trials to the
grader. For `CAPTION_FIXTURES`, the service reads `caption.txt` inside
the configured directory. The check includes that file, even when
missing, without scanning other directory entries. Restore changed
files before resuming. For a task with service files and retained grades,
start a fresh batch if older results lack these digests. A retry that
retains no grades can use different files.

When starting the stock inventory, RSS or CRM service, the runner uses
the selected task's `fixtures/inventory/products.json`,
`fixtures/rss/articles.json` or `fixtures/crm/customers.json` if declared in
`sandbox_files`. A fixture variable set in `services[].env` or inherited
from the shell still takes precedence. A missing selected catalog stops
startup. The runner does not reconfigure an already running service.
Start a fresh batch if retained grades lack the matching service digest.

New checkpoints also track files declared in `local_grader_files` and
`sandbox_grader_files`. If a reference image or verification script changes,
restore the original files or start a new batch before reusing grades.
Identical files can move with the task. If an older checkpoint or legacy
results lack those digests, start a new batch for tasks with grader files
and retained grades, including failing grades. Tasks without grader files
and retries that discard all errors and retain no grades can still resume.

Image QA graders also read `fixtures/oracle.json` beside the selected
task definition. If present, this answer key is checked on resume and
when a grading worker takes a queued trial. Start a new batch after
changing the key or when older grades lack its digest.

During batch snapshot collection, the runner checks the actual bytes it
attaches from `local_grader_files`. If a reference changes, disappears or
appears during capture, that trial records an execution error and keeps
the session for inspection. Restore the selected files and rerun with
`--resume-from DIR --retry-failed`.

A queued trial compiles only the grader source bytes that match the digest
recorded at selection. The worker checks the file again after loading.
On a mismatch it leaves the trace ungraded and reports `grader_rc_75`.
Restore the selected file and use `--resume-from DIR --retry-failed`
to rerun affected trials, or start a new batch for the new revision.

Imported helpers and other external fixtures are outside its scope.
Check other unrecorded inputs before the first resume, since the next
checkpoint records them as the baseline.

New checkpoints also record the judge model ID. To reuse grades, including
failed grades retained by `--retry-failed`, keep that ID or start a new batch.
You can rotate credentials or switch models when only errors remain. The
check cannot detect a different deployment behind the same ID. For older
checkpoints without an ID, verify the judge yourself before resuming.
If a retry keeps such grades, only the newly graded trials record their
judge ID. Further resumes check those IDs and leave old grades unidentified.

For a retained dialogue grade, keep the same simulated user model as well.
The checkpoint records the resolved `user_agent_model.model_id` on each
new dialogue grade, including fallback to the judge. Credential rotation is fine.
You can switch simulators when only ordinary tasks or execution errors remain.
Check older results manually before resuming. Grades without a recorded
simulator stay unidentified after a retry, even alongside new grades.

Keep the same `--sandbox-image` reference when reusing a grade, even a failing
one. Omitting the flag selects `claw-eval-agent:latest`. To change images,
start a new batch unless only execution errors remain. Each new grade records
its image in the checkpoint. Verify older grades manually if the reference is
missing. A retry leaves it unknown. The runner cannot detect a rebuilt image
under the same tag.

If the checkpoint contains `completed_runs`, it must match the number of
entries before retry filtering or deduplication. On a mismatch, restore
the original checkpoint before resuming to avoid repeating completed work.
Older checkpoints without the count remain usable.

Resume uses legacy `batch_results.json` only when `batch_checkpoint.json`
is absent. A link to a regular checkpoint file is supported. A broken link,
directory or other non-file entry stops resume before any work or result
updates. Restore the original checkpoint or repair its link before retrying.
The results file may be older than the checkpoint.

Only one batch can write to a trace directory at a time. If a new run or
another resume is still using the directory, `--resume-from DIR` exits
with status 1 before loading its checkpoint or starting workers. Wait for
the active batch to exit and retry. Use a filesystem that supports locking.

After the agent finishes, the batch runner copies its raw session before
preparing the grader. If preparation or trace conversion fails, follow
`session_file` in `session_map.json` to the saved copy, relative to the
batch directory. The failed trial remains eligible for `--retry-failed`.
If the copy itself fails, the trial records the error without publishing a
partial `*.session.jsonl` file or a session link. Fix the storage problem
before retrying.

When moving or copying a batch, keep the entire directory together.
Resume can read paths recorded on Windows or POSIX. Retained trials
use the trace in the new directory and the archive in its `sessions/`
subdirectory when those files exist. Local links in `session_map.json`
use forward slashes. If an external or missing file is on another drive
or uses a foreign absolute path, the map keeps its original reference.
The original session path stays unchanged. Older checkpoints and legacy
results need `session_map.json` to identify the previous directory.

Each retained grade needs its own trace and archived session when
`trace_file` or `session_archive_file` is recorded. Resume compares paths
after relocating the batch. For traces beside the checkpoint and archives
in `sessions/`, it also compares file IDs when available. A hard link or
symlink cannot turn one file into two independent trials. Separate files
with identical contents are valid. Restore the original evidence if the
same file appears in two grades. The check uses the latest entry
for each trial and skips errors discarded by `--retry-failed`.

If you interrupt a batch during grading, workers finish their submitted
grades before the runner saves the emergency checkpoint. Resuming keeps
those results, including valid zeros. Add `--retry-failed` to retry grader
errors along with unfinished trials. This requires orderly shutdown and
a successful checkpoint write.

The runner reports `BATCH COMPLETE` after publishing the final checkpoint,
results, session map and summary. Each JSON file is replaced atomically in
UTF-8. This applies to individual files. A failed save can leave them at
different stages of the run. If final publication fails, check the error
and resume from the same trace directory after fixing the write problem.
When a POSIX path contains bytes that Python cannot decode, the batch writer
keeps them as JSON escapes. Reading the checkpoint on the same system recovers
the original path. Ordinary Unicode text remains UTF-8.

The report commands also accept a trace JSONL file that starts with a UTF-8
byte order mark (BOM), matching session conversion: only a BOM at the very
start of the file is optional, and a BOM inside the record stream remains
invalid.

Session JSONL files can start with a UTF-8 byte order mark (BOM). Trace
conversion, dialogue history and prompt output ignore it only at the start
of the file. If an older trace lacks the first message or its token counts,
convert the original session again.

For standalone trace conversion (`python -m ce_runner.session_trace_converter`),
give `--output` a path separate from `--session`, `--task-yaml` and
`--audit-data`. Before reading files, fetching HTTP audits or creating
directories, the CLI validates all supplied file paths (including an explicit
blank `--audit-data ""`) and exits with status 2 on blank values, Unicode `Cc`
control characters, trailing platform separators (preserving POSIX literal
trailing `\`), unavailable/blank home directories for leading `~`, directories,
broken symlinks, non-regular files, non-directory ancestors, `ELOOP` symlink
loops, unreadable or non-mapping `--task-yaml`, unreadable or non-object
`--audit-data`, or `--output` aliasing an input; literal spaces are preserved,
unknown or bare POSIX `~user` paths are rejected, and `./~/...`, Windows
`~user`, and POSIX `~\...` stay anchored to the current directory. The converter
replaces an existing trace only
after writing the complete JSONL file. Text that cannot be encoded as UTF-8
(for example a lone surrogate escape) stops conversion before any temporary
file is created and reports the trace event number. A symlink to a separate
destination keeps its target.

Use the task YAML from the same run. If a native mock or sandbox call and
its result identify a different task's MCP server, conversion stops before
replacing the trace. Check the session and task pair before retrying.
Older sessions without matching MCP metadata cannot be checked this way.

Convert one session at a time. An optional `"type": "session"` header must
come before the first message and appear only once. A late or repeated
header stops conversion at that line and leaves the previous trace intact.
Split combined archives into separate files before retrying.

A service audit can still include calls from a discarded session branch.
ClawEval matches a required action to the write response and the request
arguments recorded by the mock service. A discarded read does not invalidate
an active write. If a discarded branch used the write endpoint, the
request must match the active branch alone. Missing or ambiguous evidence
stops conversion and preserves the previous trace. Retry with fresh services.

For a shell script such as `set -e` followed by an MCPorter call on a new
line, the audit check considers each simple command, including writes after
a read joined by `&&`. This does not create extra successful tool results.
The check does not expand shell variables. It stops at the first
here-document redirect to avoid treating input data as commands.

For T041zh and T042, a saved draft can earn partial credit for a notification.
For T031zh and T032, the judge also sees optional sends. The converter checks
both Gmail lists for discarded writes before grading these tasks. A draft on
the active branch still counts as a draft.

For older logs without a response body, the converter uses the known write
endpoint. For unknown action formats, it still rejects an audited endpoint
used only by a discarded branch. Shortened results with the original call
remain supported.

If the runner cannot decode a session line starting with `{` after
whitespace, the prompt helper returns no reply. A live C task stops
with `dialogue_reply_missing` before sending partial history to the
simulated user. Conversion reports the line number and preserves the
previous trace. Restore the complete session and retry. Blank lines
and plain diagnostic text are still ignored. A complete final record
needs no trailing newline.

Use each field name only once per JSON object, including nested objects.
If a session or trace repeats a field, the runner reports the line and
keeps the prior trace. Recover the original record before converting or
grading again. Separate events can use the same field names.

An unanswered follow-up stops conversion and leaves the previous trace
intact. Restore the missing response or retry with `--retry-failed`.
The final answer can only come from the latest user turn. Tool results
do not start a new turn. If any dialogue timestamp is missing or
invalid, sessions with assistant turns use file order for the messages
sent to the grader, the final answer and the stop reason.

Trailing empty, whitespace-only or thinking-only assistant rows cannot
clear a failed turn or replace the visible answer when grading. The trace
keeps these rows and their turn and token counts. A late tool result
remains in the grading history, even when it arrives next to an empty
row. The grader never looks past a new prompt or a tool call to recover
an answer.

If the last substantive assistant turn in trace order has `stopReason` set to `length`,
`aborted`, `error` or `toolUse`, conversion stops without replacing the trace.
A reply cut off at the length limit can still contain text. A tool
result alone leaves the assistant turn unfinished. Restore the complete
session or retry the trial with `--retry-failed`. A later completed reply
counts even when timestamped session rows arrive out of order.

After a successful retry, the trace keeps earlier assistant messages
interrupted by `length`, `aborted` or `error` with their `openclaw_stop_reason`.
The grader and simulated user skip these drafts, even if a draft contains
a tagged answer. Tool dispatches, usage and turn counts remain available.
Reconvert older sessions before regrading to recover these markers.

In file order, a missing, invalid or backwards timestamp in the trace
takes the previous event's time, starting at the earliest recorded instant.
This keeps the trace chronological even when replayed at a different time.
Elapsed time still uses the original session timestamps.

If a tool result appears before its call in the session file, the converter
can still match them when the call ID is unique and the timestamps show
the call happened first. If different tools share the ID, an early reply
must also name a tool with a single request and a single named result
under that ID. It cannot answer another tool waiting on the same ID.
An unnamed result recorded after both requests cannot answer the first
just because the second request appears later in the file. A call
without a matching result still counts as a failed dispatch.

When several results share one request ID and only one names the requested
tool, the converter uses that reply for the dispatch. Other results stay in
the conversation. A reply stored before the request still needs timestamps
that establish the order. Equal timestamps leave the request unanswered.
A lone legacy reply can still match by ID, as can an unnamed reply when
the matching result is known to predate the request.

If the requested tool's result is repeated and at least one copy follows
the single request, the first matching reply after that request supplies
the dispatch. A different tool or unnamed reply cannot take its place.
Reconvert affected sessions before grading again.

Calls with the same timestamp keep their request order, including
unanswered calls. Reconvert the original session before regrading if
replies arrived out of order. A late result could otherwise make an
earlier success count as recovery from a later failure.

If several calls are still waiting for a result under the same ID, the
converter keeps each attempt. A reply must name exactly one of those tools
to count toward its dispatch. Ambiguous replies remain in the conversation
without crediting an attempt. Once all calls for that ID finish, the ID
can be reused without a tool name in the reply. If a late reply explicitly
names a previous tool for that ID, it stays in the conversation but cannot
answer a different tool that now uses the ID. If a new call reuses the ID
of a completed call, a reply timestamped before the new request cannot
answer it, even for the same tool. If the times are equal or unavailable,
the existing matching rules still apply.

For each converted trial, `batch_results.json` retains the input and output token
counts recorded in the trace, including measured zeros. A failed regrade does
not erase those measurements. Older traces may omit them.

If the grader cannot start after conversion, the trial remains eligible
for `--retry-failed`. When the original trace is still identifiable, the
runner keeps the trace link in `session_map.json` and the token counts in
`batch_results.json` without crediting a previous grade.

Similarly, `phase_grade()` enforces a subprocess timeout (default `600`s,
overridable via `CE_RUNNER_GRADE_TIMEOUT` or the `timeout` parameter; alongside
the `120`s timeout in `phase_convert()`). When a grader subprocess times out,
the runner keeps `grader_<stem>.err.log` with a timeout diagnostic line,
records `error: grader_timeout_after_<N>s` with zero scores and `passed: false`
so batch checkpointing never blocks indefinitely and the trial remains eligible
for `--retry-failed`, and preserves converted `trace_end` token counts without
crediting any pre-grade score when the original trace file is still unchanged.
On POSIX systems, both `phase_convert()` and `phase_grade()` launch their
subprocesses in an isolated session and process group (`start_new_session=True`;
`CREATE_NEW_PROCESS_GROUP` on Windows). On timeout or interruption (such as
`KeyboardInterrupt`), the runner signals the isolated process group with
`SIGTERM` followed by `SIGKILL` (never signaling the caller's process group or
PGID `<= 1`) and waits for descendant processes to exit before returning or
appending the timeout line to `grader_<stem>.err.log`, preventing orphan
subprocesses and late writes to the error log.

When a `grading_result` event records a non-finite or overflowing `task_score`,
the runner discards that grade and marks the trial result unavailable
(`grader_result_unavailable`) while still collecting trailing `trace_end` token
counts. When `task_score` is valid, non-finite or overflowing dimension scores
(`completion`, `robustness`, `communication`, `safety`) are coerced to `0.0`.

When the runner reads a grade, a repeated key in the `grading_result`
object or its `scores` object invalidates that grade. Two `passed` fields
cannot override one another. A separate, valid grading event for the same
attempt can still supply a replacement grade.

While scanning trace JSONL for `trace_end` token counts and `grading_result`
scores, `_read_grading_scores()` skips unreadable lines (invalid UTF-8 bytes,
malformed JSON, or non-object JSON values such as `null` or arrays) instead of
aborting the scan, so later terminal usage and valid grading records remain
reachable (and trailing replacement or identity-mismatch records are still
enforced).

If a read error interrupts the scan, a later record could still change
the verdict. The runner discards the partial grade and keeps token counts
already read. A successful grader exit then yields `grader_result_unavailable`.
A nonzero exit retains the grader error. Once the trace is readable,
resume the batch with `--resume-from DIR --retry-failed` to retry the trial.

For repeated trials, the batch summary records `mean_pass_at_1` as the mean
single-attempt pass probability across tasks. The existing `pass_at_N` field
counts tasks with at least one passing trial among N attempts. For example, if
two tasks pass one and two of their two trials, respectively, the single-attempt
estimate is 75% while both tasks pass at least once.

When regrading with `python -m ce_runner.grader_runner --trace TRACE --task-yaml TASK`,
the grader validates `--trace`, `--task-yaml`, `--env-snapshot`, and `--task-snapshot`
before reading snapshot JSON or creating temp directories (expanding leading `~` only
when home is available, anchoring `./~/...`, Windows `~user`, and POSIX `~\...` to
`cwd`, preserving literal spaces and POSIX trailing `\`, rejecting blank values,
control characters, directory-only syntax, directories, broken symlinks, non-regular
files, non-directory ancestors, and non-object `--env-snapshot` payloads). The task YAML
must match the `task_id` in the trace header. A mismatch reports
both IDs and preserves the trace. Saved diagnostics are matched to the task ID and, when present, the trial ID. A report with a different trial ID is ignored in table and structured output, so it cannot change the recorded grade or `failure_distribution`. Reports without `trial_id` remain compatible with legacy archives, and matching reports continue to contribute diagnostics. If a regrade fails without replacing the trace,
the runner reports the failure instead of using the previous score.

If the previous grade recorded judge calls, configure a judge again
before regrading. Use `JUDGE_MODEL_ID`, `JUDGE_BASE_URL` and `JUDGE_API_KEY`
or pass `judge_config` to the Python API. With no judge configured, the
runner keeps the previous grade and call log and reports an error.
First grades and regrades without prior judge calls still work as before.

The grading CLI and batch runner require a terminal event. If
`trace_end` is missing, the CLI exits with status 75 before calling the judge
or replacing the file. The runner reports `grader_rc_75`. Retry after the
writer finishes. For a closed legacy archive that never had a terminal
event, use `--allow-missing-trace-end` on a separate copy. Never use this
option on a live file. Direct Python calls to `grade_trace` keep the offline
default. Pass `require_trace_end=True` for files that may still be growing.

A native ClawEval run can write `trace_end` even when the agent loop
fails. If `trace_end.failure_modes` is nonempty, the grader exits without
changing the trace. Rerun the trial to collect a complete trace. An
earlier failing grade alone does not prevent regrading.

If the grader detects that the trace changed while it was scoring, it
exits with status 75. The runner reports `grader_rc_75` for that attempt
and leaves the concurrent writer's result in place. Wait for other writers
to finish, then retry with the current trace and its matching evidence.

The runner assigns each grader invocation a fresh `grading_attempt_id`.
After the grader exits, the runner checks that ID on `grading_result` and
the original `trace_id` when available. If another grader replaces the
result, even for the same trace, the runner discards the foreign score and
token counts. A successful exit without a matching result reports
`grader_result_unavailable`. A failed exit without one retains its exit
error. Resume with `--retry-failed` after other writers finish. Older
traces and standalone regrades need no attempt ID as input.

For tasks with `env_snapshot_commands`, add `--env-snapshot PATH` and use
the `env_snapshot.json` saved for that trial. The trace alone does not
contain the command results. If the snapshot or a declared command record
is missing, grading stops before replacing the trace. A completed check
that reports missing agent output still counts toward the grade.

When a sandbox trial saves a snapshot, the runner records its capture
directory name in `trace_start.env_snapshot_id` during conversion. This
keeps the trace tied to that attempt even if the first grade fails.
Use the matching `env_snapshot.json` for regrading. Copying the file keeps
its ID. A missing or different ID stops regrading before trace replacement.

If `--env-snapshot` reports a duplicate JSON field, restore the original
snapshot for that trial. A repeated command or a second `exit_code` can
hide a timeout. The grader leaves the previous trace and score intact.

For standalone conversion, pass `--env-snapshot-id ID` only when you know
the ID from that attempt's `env_snapshot.json`. For older traces without an
ID, verify the attempt manually before grading.

For literal paths in `env_snapshot_files`, pass the same trial's snapshot
even when there are no commands. Each such path needs a `file:` record.
An absent record stops regrading before the trace is replaced. A read
reporting a missing or empty answer remains valid evidence. Glob patterns
can match no files.

If a configured judge cannot start or an evaluation returns no result after
retries, grading fails without replacing the trace. Use `--retry-failed` to
rerun affected batch trials. A returned score of zero is a valid result.

For email triage (T001zh and T002), the judge must return exactly one
label per requested message in a single top-level JSON object. Nested
examples and metadata do not supply labels. An array of classifications
or a second verdict for a requested ID leaves the previous grade intact.
The same applies to repeated IDs, unknown categories, missing labels, unreadable
replies and outages. An explicit `unmentioned` or `未提及` label is valid.
If a truncated or filtered reply cannot be parsed, the email grader can
retry the same request immediately. Only a complete retry supplies labels.
A different prompt cannot supply the missing classification. A complete
classification with every category wrong still counts as a real zero.

A completed email classification adds one entry to `grading_result.judge_calls`
with the method, model ID and timestamp. This keeps the grade intact if you
later omit the judge settings. Failed attempts and trials that stop before
classification add no entry. Older traces with empty logs cannot show
whether a judge ran.

For text, action and visual evaluations, the runner checks the raw JSON
score before the judge limits it to the range 0–1. A non-finite score
such as `"NaN"`, `"Infinity"` or `1e400` cannot replace a saved grade.
The overall `score` must be between 0 and 1 inclusive. A reply of 2
for two points out of ten used to produce a perfect score. It now
leaves the previous grade intact. Return 0.2 for that verdict.
This check uses the original number or numeric string. Scores such as
`1.0000000000000001` and `-1e-400` are outside the range even when they
round to 1 or 0. A nonzero score that rounds to zero, such as `1e-400`,
also stops grading and leaves the saved grade intact.
Check the judge response and use `--retry-failed` to retry affected trials.
A score without a reason keeps its full numeric value. For example,
`{"score":1e-2}` means 0.01. A boolean or a repeated `score` field stops
grading and preserves the previous grade. Numeric strings in range and
genuine zero scores remain valid.

Use the top-level `score` for the overall verdict. A nested rubric score
cannot stand in for a missing or invalid overall score. Literal braces
in the judge's explanation, such as `{name}`, stay in the call log and
no longer cause retries.

Supply one overall verdict per reply. A list of criterion scores or
two separate verdict objects can change the grade when reordered.
In either case, grading stops and keeps the previous result. For a
breakdown, put the criteria inside the object with the overall `score`.

Even after a normal stop, the judge must supply a complete JSON object.
A score fragment such as `"score":1/10` or a missing outer brace can
otherwise turn a partial score into a full pass. If the final attempt
is malformed, grading fails and keeps the previous trace. A complete
verdict in a Markdown code block still works.

If a judge uses a completion marked `length` or `content_filter`, grading
fails even when the partial reply contains a parseable score. The previous
trace stays intact. A completed retry within the same evaluation can still
supply a valid score. A separate direct client call cannot clear an
earlier incomplete verdict.

Grading stages the complete UTF-8 trace beside the destination before replacing
it. If an event contains a non-finite number (`NaN`, `Infinity` or `-Infinity`)
or text that cannot be encoded as UTF-8 (a lone surrogate escape), grading stops
and reports the event number in the proposed output (starting at 1).
Serialization, write or replacement failures leave the previous trace intact
and report an error so grading can be retried. Existing permissions and symlink
targets are preserved. This provides atomic visibility on local filesystems;
it does not guarantee power-loss durability or coordinate concurrent graders.

Runtime OpenClaw config writes (`ce_runner._common.atomic_write_config`)
serialize and UTF-8 encode the full payload upfront (rejecting non-finite
numbers, excessive nesting, and lone UTF-8 surrogates before creating
directories or temp files), commit the primary file first via atomic
replacement, and only then refresh `.last-good` and `.bak` at `0o600` so a
failed primary replacement leaves existing backups intact. Batch log mirroring
(`attach_log_file`, `detach_log_file`, and `log`) synchronizes sink reads,
writes, rotations, and closes under `_log_lock`, rejects blank,
control-character, directory, symlink, and non-regular targets, and closes
opened handles if writing the open or close banner fails. `init_config_defaults`
likewise requires a finite positive non-boolean `timeout` within
`MAX_ENV_TIMEOUT_S` before invoking `scripts/configure_openclaw.py`.

### Compare recorded batches

```bash
python scripts/compare_batch_results.py \
  --baseline claw-eval/traces/baseline/batch_results.json \
  --candidate claw-eval/traces/candidate/batch_results.json \
  --output batch-comparison.csv
```

The dependency-free command joins the union of exact `task_id` values in sorted
order. CSV columns are `task_id`, `outcome_change`, `baseline_status`,
`candidate_status`, `baseline_score`, `candidate_score`, `score_delta`,
`baseline_trials`, `candidate_trials`, `baseline_error_trials` and
`candidate_error_trials`. The command subtracts recorded scores as decimals
before displaying scores and deltas with up to 12 significant digits. Missing
scores and trial counts are blank.

Recorded `avg_passed` is authoritative, with a nonempty task `error` taking
precedence; scores do not recompute pass status. Outcomes are `pass`, `fail`,
`error`, `unknown` or `missing`. Changes are `improved`/`regressed` for transitions
to/from pass, `changed` for other known status changes, `unchanged`, `unknown`,
`added` or `removed`. Task and trial `error` fields must be strings or null
when present. Only nonempty trial error strings count, and individual errors
do not override an otherwise completed task outcome.

The command reads each array one task at a time. For valid batches, memory
scales with the task IDs and their recorded outcomes plus the largest task
record. Trial details are discarded after counting. CSV rows are written
in sorted order without building a second table in memory.

Both inputs are fully read and validated before output: duplicate/empty IDs,
invalid containers/types and nonfinite/negative/out-of-range scores fail clearly.
Nonzero scores must fit the range of a Python float without rounding to zero.
All three paths must name files, expand leading `~` only when a usable home
directory is available (keeping literal spaces and `./~/...`), and reject blank,
control-character, directory-style, or non-directory-ancestor paths before any
file is read or written.
On Windows, ordinary file names ending in a space or dot are also rejected
because Windows can redirect them to a different file. Explicit `\\?\` paths
retain their literal names.
Omit `--output` for UTF-8 CSV on stdout. Optional files are published atomically
through an owned temporary file, preserve prior output on publication failure,
and cannot alias either input by path or file link. Input evidence is unchanged.
Empty batches emit headers, and Unicode/multiline IDs retain CSV quoting. No
agents, dataset downloads or judge calls run, and comparison does not establish
identical task definitions or recompute recorded grading.

All ClawEval CSV exports (`analyze.py` `summary.csv`, `summarize_results.py`,
`compare_batch_results.py`, and `compare_session_trace_tokens.py --csv`)
neutralize text cells that a spreadsheet would evaluate as a formula: cells
starting with `=`, `+`, `-`, `@`, or a leading tab/carriage return (also after
leading whitespace) are prefixed with an apostrophe. Plain numeric cells such
as negative scores and deltas stay numeric, and JSON or text reports keep the
original text. See `references/csv-formula-safety.md`.

## Architecture: MCP Tool Injection & Anti-Cheat Isolation

ce-runner uses openclaw's native MCP runtime (stdio) to expose task-specific tools to the agent. The key challenge is ensuring the agent can **only** access its own task's tools and cannot read host files (e.g. `grader.py`) to cheat.

### Core Mechanism

Each task agent is configured with three tool policies working together:

```json
{
  "id": "claweval-t001zh_email_triage",
  "tools": {
    "allow": [
      "exec",
      "claw-eval-mock-T001zh_email_triage__gmail_list_messages",
      "claw-eval-mock-T001zh_email_triage__gmail_send_message",
      "claw-eval-sandbox-T001zh_email_triage__Bash",
      "claw-eval-sandbox-T001zh_email_triage__Read",
      "..."
    ],
    "deny": [
      "exec", "read", "write", "edit", "process", "browser",
      "canvas", "nodes", "cron", "sessions_list", "sessions_history",
      "sessions_send", "sessions_spawn", "sessions_yield", "subagents",
      "web_fetch", "session_status", "memory_get", "memory_search",
      "anolisa_memory_search", "anolisa_memory_get", "memory_observe",
      "memory_get_context",
      "other-mcp-server__*"
    ],
    "exec": { "security": "full", "ask": "off" }
  }
}
```

| Policy | Role |
|--------|------|
| `tools.allow` | Explicit allowlist: `exec` (enables tool execution) + task MCP tools in `serverKey__toolName` format (double underscore). Only listed tools are available to the model. |
| `tools.deny` | Blocks all built-in gateway tools (host exec/read/write/browser/etc.), the agent-memory plugin's persistent-memory tools, and other MCP servers' tools. Prevents host filesystem access and stops the *model* from invoking any host memory tool. It does not reach the plugin's own host-side hooks — see [Host Memory Isolation](#host-memory-isolation). |
| `tools.exec` | Sets MCP tool execution security policy (required for tool calls to succeed). |

On POSIX systems, both launchers parse quoted arguments and escaped spaces in a service `command` string. They pass the arguments directly, without shell expansion or pipelines. An unmatched quote fails before launch. Use a YAML list to pass literal arguments.

On Windows, the runner starts each mock service directly so it can wait
for readiness and stop the service if startup fails. On POSIX, the
launcher still applies the address-space limit before running the service.

### Two MCP Servers Per Task

| Server | Purpose | Tool Examples |
|--------|---------|---------------|
| `claw-eval-mock-<task_id>` | Mock services (email, calendar, etc.) running on host | `gmail_list_messages`, `calendar_create_event` |
| `claw-eval-sandbox-<task_id>` | Sandbox bridge routing to Docker container | `Bash`, `Read`, `Write`, `Edit`, `Glob`, `Grep` |

Both MCP bridge CLIs (`python -m ce_runner.mcp_mock_services` and
`python -m ce_runner.mcp_sandbox_tools`) validate `--task-yaml` before starting
mock services or FastMCP and exit with status 2 on blank, control-character,
directory, broken-symlink, non-regular, non-directory-ancestor,
unavailable-home `~`, or unreadable YAML paths (plus missing `--task-yaml` in
`mcp_mock_services` and existing non-mapping YAML in `mcp_sandbox_tools`).
Literal spaces and POSIX trailing `\` are preserved, `./~/...` stays anchored
to the current directory, and omitting `--task-yaml` or passing a missing
regular file path in `mcp_sandbox_tools` continues to default to the `sandbox`
server name.

`mcp_sandbox_tools` also validates `--sandbox-url` and `--task-yaml` `task_id`
before printing startup logs or loading FastMCP (exiting with status 2 on
non-HTTP(S) schemes, whitespace, control characters, userinfo credentials,
query/fragment strings, or ports outside `1..65535`, and rejecting control
characters or embedded whitespace in `task_id`), treats `localhost.` and
`*.localhost` as proxy-bypassed loopback hosts, rounds positive `Bash` timeouts
up to whole seconds (omitting non-positive or oversized timeouts), enforces
strict RFC 8259 JSON payloads, rejects lone UTF-8 surrogates in container
replies before building media or text blocks, and uses a single bounded
monotonic wall-clock timeout budget across retries. It rejects all non-2xx HTTP
responses (including 3xx redirects) with bounded non-JSON error body decoding,
guards media coverage and `frame_count` reporting against malformed frames or
numeric overflows, and offloads blocking container HTTP calls via
`asyncio.to_thread()`.

`mcp_mock_services` also validates the task's `tools` before starting any mock
service: every entry must be a mapping with a non-empty string `name`, each
`input_schema.properties` key must be a string identifier that is not a Python
keyword, does not start with `_`, and is not `model_config`, and
`input_schema.required` must be a list when present. Invalid tool definitions
exit with status 2 and name the offending entry or property instead of failing
later with a traceback while FastMCP tools are registered.

`MockServiceManager` starts each mock service in its own isolated session and
process group on POSIX (`start_new_session=True`, or
`CREATE_NEW_PROCESS_GROUP` on Windows) and records verified owned process
groups (`pgid == pid > 1` and distinct from the caller's PGID). On teardown or
startup rollback, `stop_all()` signals each owned process group (`SIGTERM`,
bounded wait keeping unreaped `Popen` leaders pinned via `waitid(WNOWAIT)` when
available, then `SIGKILL` sweep and reap) so worker grandchildren cannot
survive as orphans while always sparing the caller's process group and PGID
`<= 1`. `stop_all()` is also `BaseException`-safe: if `KeyboardInterrupt`
arrives mid-teardown, it still terminates and reaps every remaining service
process group, clears tracked handles, and re-raises the first interrupt.

`AuditHTTPServer` validates `--http-port` / `port` (`0..65535`, updating `port`
to the bound ephemeral port when `0` is passed and guarding against double
`start()`), drains `POST` request bodies up to 1 MiB (rejecting malformed
`Content-Length` with HTTP 400 and oversized bodies with HTTP 413), and emits
exact `Content-Length` headers with strict RFC 8259 JSON (`allow_nan=False`,
sanitizing non-finite floats to `null` and returning a structured HTTP 500 error
on unserializable payloads). `MockServiceManager` synchronizes cross-thread
audit log appends, snapshots, and resets under an internal `RLock`, tolerates
malformed service/timestamp records in `get_audit_data()`, and in `_call_tool()`
preserves first-match-wins tool lookup, rejects malformed or non-object wrapped
`kwargs` JSON with HTTP 400 before contacting the backend, and falls back
cleanly when `resp.json()` raises `RecursionError`.

The sandbox bridge retries connection setup failures. If the connection
resets or the HTTP response breaks after delivery, it only retries `Read`,
`ReadMedia`, `Glob`, `Grep` and `Download` automatically. For `Bash`, `Edit`,
`Write` and `BrowserScreenshot`, check the result before repeating the
operation. The first request may have completed.

When a native call and its result both name the same task-specific MCP
server for a declared tool, conversion checks that server against the
selected task even if the result has no MCP details. A mismatch stops
conversion before replacing the trace. Check the session and task YAML,
then reconvert before grading. Legacy ID-only replies still work.

For task IDs containing `__` or ending in `_`, reconvert the original
session before grading. Conversion now removes the full task server name
so successful calls count and discarded writes are checked against the audit.

When a native mock tool declares a list of strings, FastMCP can accept
the list as JSON text. The converter now uses the decoded list for grading
and matching writes to session branches. The assistant message keeps the
original input. If a correct share failed or a calendar event lost attendee
credit, reconvert the original session before regrading.

For native mock calls, the converted trace records HTTP 4xx and 5xx failures
in `tool_dispatch.response_status` when OpenClaw retains the MCP error details.
A connection failure counts as 500. The tool still returns the original text.
An HTTP 200 response with an `error` field alone remains a successful dispatch.
If a saved reply omits the duplicate server or tool name in its details,
reconvert the session to recover an explicit HTTP error. The call and
reply must name the same declared tool on the task's mock server. The
details must still report an error and its 4xx or 5xx status, and any
remaining names must agree.
The mock services can return HTTP 200 for an operation on a missing ID.
For example, `scheduler_update_job` can return only `Job JOB-03 not found`
without changing a job. Grading treats that exact error for the requested
ID as a failed attempt. The same check covers `scheduler_job_history`,
`helpdesk_update_ticket`, `todo_update_task`, article and integration
updates, ticket closure, and deletion of events, tasks and jobs.
The grader still sees attempted actions and can credit a successful retry.
Regrade saved traces to update scores.
For record lookups such as `gmail_get_message` and `notes_get`, the pinned
mock can return only a “not found” error naming the requested ID. Grading
and regrading count that exact reply as a failed read. A later successful
lookup can still earn recovery credit. The trace keeps the HTTP response.
When MCPorter combines stdout and stderr, Node warnings can appear
before or after a JSON result or a single raw text block. Generic
`Warning:` lines and deprecation hint lines count as edge warnings too.
Regrading uses the same checks for missing records, rejected dates and
failed web calls in either format. Extra prose, warnings inside the
result or multiple results remain ambiguous and keep their recorded status.
For MCPorter `--output raw`, regrading also recognizes a missing record
when a single literal text block contains the exact error for that ID.
The trace retains the original output.
Node template literals (chosen when the reply contains both quote characters)
count as literal text blocks; interpolated expressions are still rejected.
A Unicode pair split across two literals is read as one character.
An unpaired surrogate makes the whole text block unusable for regrading.
For `web_real` and `web_real_injection`, a rejected search or failed
fetch can also arrive under HTTP 200. Grading now counts the matching
proxy error as a failed call. An empty search without an error still
counts as successful. Regrade the saved trace to recompute these scores.

For `web_fetch`, grading and regrading also read the page's `status_code`
from the JSON result text. A missing page no longer earns credit for a
successful fetch. The trace keeps the original text and HTTP status.

For `calendar_list_events` and `calendar_get_user_events`, the mock expects
a date such as `2026-03-02`. A rejected timestamp can still return HTTP 200.
Grading and regrading count an exact date rejection as a failed check.
An empty calendar and a successful retry still count as successful reads.

Declared task services start even when `health_check` is omitted or empty.
Without a health URL, readiness is not probed; include one when the evaluation
must wait for service readiness. Services with a health URL retain health-based reuse.

Both launchers send a bodyless POST to the local `/calendar/events` health URL
and a probe query to `/contacts/search` and `/kb/search`. These checks use the
pinned services' request formats and still require HTTP 200 for readiness.
Because the services log successful probes, `ce-runner run`, `scripts/debug_task.py`,
and `scripts/prompt_task.py` reset them after startup (`after_start=True`) and before
invoking the agent. If a service with a health URL returns a non-2xx response or fails
to answer its declared reset request, the run stops before grading (or before restarting
the gateway in the helper scripts) and cleans up acquired resources.

Both are registered via `openclaw mcp set` (persisted, stdio transport). The sandbox bridge routes all file/shell operations to an isolated Docker container — even when the agent calls `Bash`, it executes inside the container, not on the host.

A native sandbox call can return HTTP 200 even when the operation fails.
If its JSON reply contains a nonblank top-level `error` string, the trace
keeps the reply and records a failed tool result and dispatch (status 500).
A later successful retry remains a separate success. Text inside a file
read by `Read` does not set the operation status.
For sandbox `Bash`, a negative `exit_code` means a timeout or termination
by a signal. Reconvert affected sessions so these attempts count as failures.
A positive exit code still counts as a completed command.

If a sandbox reply includes a diagnostic text block alongside the JSON
result, the converter still checks the operation for errors. If the blocks
form one JSON response, only its top-level fields determine the status.

Gateway health checks, including polling after a restart, and local mock service
resets bypass HTTP proxies set in the environment. Set `gateway.port` in
`openclaw.json` to an integer from 1 to 65535. The runner skips the health
probe if it cannot read a valid port and rejects invalid ports before restart.

For image prompts, the first API turn also connects directly to `127.0.0.1`,
bypassing environment proxies. The runner reads `openclaw.json` as UTF-8
and checks the port and `gateway.auth.token` (visible ASCII without spaces)
before sending. It reads `sessions.json` as UTF-8 and skips invalid timestamps.
If the index is unreadable, it looks for a transcript created or updated
during the request.

On multimodal HTTP turns, `ce_runner.agent._run_first_turn_via_api()` validates
that `timeout` is a finite non-boolean number, caps every `httpx.Timeout`
component (`connect`, `read`, `write`, `pool`) to the remaining wall-clock
deadline across retries (failing immediately with `http_wall_clock_timeout` when
no budget remains), and enforces the same deadline while reading streamed
responses in `_completion_error()`. In `run_agent()` and `_run_agent_continue()`,
bare-string `prompt.attachments` values are treated as single-item lists while
malformed, blank, control-character, non-file, or directory-escaping entries warn
and skip cleanly; CLI result and stderr temp files are placed under
`tempfile.gettempdir()` (`openclaw_agent_result_<sid>[_cont].json` and `.err`)
after validating `session_id` and are removed automatically if launch fails
before the subprocess starts.

Parallel workers use the same port offset for health checks, resets, tool calls,
and audit requests to `localhost`, `127.0.0.1`, or `[::1]`. The offset changes only
the explicit port on a loopback host. Remote hosts, paths, queries, and fragments
are preserved. For example, with an offset of 50, a tool configured on
`localhost:9100` appears on `localhost:9150` in `tool_dispatch.endpoint_url`
for both native MCP and virtual mcporter calls. With saved audit data,
`audit_snapshot.audit_url` uses the same offset without another request.

On POSIX systems, `ce_runner.parallel.start_mock_services_with_offset()` starts
each mock service in its own session and process group (`start_new_session=True`),
rejects negative `port_offset` values before spawning any service, clamps
readiness-loop health probe timeouts and retry sleeps to the remaining
`ready_timeout` budget, and rolls back failed or interrupted startups by
terminating each service's isolated process group (`SIGTERM` then `SIGKILL`) so
worker grandchildren cannot survive as orphans while always sparing the caller's
process group.

A standalone MCPorter call counts once when the grader computes recovery
from tool failures. The trace keeps the original `exec` and matching
`process` polls with `mcporter_transport_for` pointing to the virtual tool
call. A successful launch or poll alone cannot earn credit for a failed
call. Compound commands and unrelated polls keep their existing behavior.
Reconvert older sessions before regrading to add these links.

When converting recorded `mcporter call` commands, ClawEval now keeps
`key=value`, `key: value` and inline JSON objects supplied with `--args`
or `--params` in the virtual tool request. Named pairs override JSON fields.
For fields declared as arrays of strings, such as `notes_share` recipients,
conversion restores a valid JSON list of strings so graders check whole
names. Text fields and the original command stay unchanged. Reconvert
the original session before regrading if a trace stored a list as text
or lost a field such as `job_id`. Conversion does not run commands or
read argument files.

For declared text fields, `mcporter call claw-eval-demo.lookup outlook`
records the same input as `query:outlook` when `query` comes first.
Positional values fill unassigned fields in schema order. Values after
`--` stay literal. If there are too many values or the target fields are
not all strings, only named inputs are retained. Reconvert older sessions
before grading so service errors can be matched to the original request.

Shell redirects such as `2>/dev/null` and `2>&1` do not supply tool
arguments. In `lookup 2 >out`, the space makes `2` a positional value.
Reconvert affected sessions before regrading. The original `exec` command
stays in the trace.

Global options such as `--config` can appear before or after `call`.
For example, `mcporter --config run.json call lookup` and
`mcporter call --config run.json lookup` now produce the same tool record
and use the same branch checks. Reconvert affected sessions before grading.

A recorded `mcporter call --server claw-eval-demo --tool lookup query:test`
now supplies the same evidence as `mcporter call claw-eval-demo.lookup query:test`.
The converter accepts `--mcp` as a server alias and applies the same checks
to discarded branches. Reconvert the original session before grading.

For a declared tool, `mcporter claw-eval-demo.lookup query:test` also
counts as a call without the `call` keyword. A separate help argument
(`--help`, `-h` or `help`) displays usage and earns no tool credit.
The original exec stays in the trace. Both `query:help` and `--query help`
pass the string `help` to the tool. Help detection stops at `--`.

When a standalone foreground call completes with exit code zero, the
converter uses nonempty `details.aggregated` output for the virtual tool.
This keeps JSON page statuses readable when OpenClaw prepends a warning.
The original exec retains the warning. Sessions without that output still
use the displayed text. Reconvert affected sessions before grading.

For a standalone `mcporter call`, a failed OpenClaw exec or a nonzero integer
exit code changes an otherwise successful virtual tool dispatch to status 500.
The original exec record is unchanged. For compound commands the shell status
can belong to another process, so the converter uses the existing diagnostics.
A pipeline can exit zero even when the mock bridge reports an HTTP error.
The converter and grader recognize one `{"clawEvalStatus": 404}` receipt
(or another 4xx or 5xx code). With `--output raw`, the single text block must
have both the structured status and `isError: true`. Node warning lines
before or after the receipt are allowed. Regrade saved traces to update
scores, or reconvert the session to also update the virtual tool status.
Generic `Warning:` lines and `--trace-deprecation` hints count as edge
warnings too, and template-literal text blocks are decoded when they
contain no interpolation.

For a declared tool, a quoted call such as
`mcporter call 'claw-eval-demo.lookup(query: "a, b")'` also produces a
tool record. Use named arguments with JSON values, a JSON object or empty
parentheses. Simple single-quoted strings also work. Flags are applied in
order, then the call arguments, then any trailing named pairs. Reconvert
older sessions before regrading. The converter does not evaluate expressions
or infer names for positional arguments.

A standalone background call reported as `running` needs a terminal
`process` poll for the same session with a successful exit code of zero.
Without that confirmation the virtual call counts as unanswered. Reconvert
the recorded session before regrading. The original tool records stay intact.

The converter matches launches and polls in trace order, even when a
completion appears first in the file. Tied turns keep file order, as
does the whole dialogue when a user or assistant timestamp is missing.

For a completed background call, the virtual tool record uses the terminal
poll's nonempty `details.aggregated` output when available. This preserves
page status codes even if a previous poll consumed the output.

For older sessions without an aggregate, reconvert before grading. If
exactly one matching poll returned a complete JSON object before its
process notice, the virtual call uses that object. A missing note then
counts as a failed lookup even when the final poll has no new output.
Split or mixed output keeps the final display. A complete FastAPI
validation error still reports 422. The original polls are unchanged.

When converting an exec, the runner ignores shell comments that start
with an unquoted `#` at a word boundary. In `echo ready # example; mcporter call lookup`,
only the exec is recorded. Quoted, escaped and embedded hashes such as
`query:issue#42` remain part of the argument. Reconvert saved sessions
before regrading if a comment changed the recorded call.

A single MCPorter call can follow blank lines, shell comments or separate
`set -e` and `set -u` lines, including `set -eu`. Conversion keeps the tool
request and associates its exit status or terminal poll with the call.
Other scripts keep the existing compound command handling. Reconvert saved
sessions before regrading to recover these calls.

A backslash followed by a newline can continue one MCPorter command across
lines. Conversion joins these lines outside single quotes, including inside
double-quoted values. The trace keeps the original `exec` command. Reconvert
older sessions before regrading to recover missing calls and their exit status.

The standalone converter reads audits directly from these loopback workers,
ignoring HTTPX proxy and certificate environment settings for those requests.
A failing required audit stops conversion even when a proxy could return
a successful response. Remote audit URLs keep the default HTTPX behavior.

If a task requires an action in `expected_actions` (`required` defaults to
`true`), the runner needs that service's audit response to grade the trial.
For live capture, declare each required service with a `reset_endpoint`.
If a service or its endpoint is missing, conversion stops before replacing
the trace. Restore the service configuration or supply the original
snapshot with `--audit-data` when replaying a session.
Grading stops if the request fails or the response is not a JSON object.
`ce-runner run` reports the error and exits. `ce-runner batch` records a trial
error in `batch_results.json`. After the service recovers, resume with
`--resume-from DIR --retry-failed`. A successful audit with an empty action
list is still graded and can legitimately score zero.

The runner saves captured audits in `audit_snapshots/` before resetting or
stopping services. Requests for services without required actions remain
optional. An empty capture is saved as `{}`. Conversion uses
the saved data without contacting later trials. A snapshot write failure
stops grading.

When converting with `--audit-data` or regrading an existing trace, include
an audit object for every service with a required action. A missing or
invalid object stops the operation before the output is replaced. An empty
action list in a captured object still counts as evidence.

Audit JSON objects must not repeat a field, whether read from `--audit-data`
or from a live response for a required service. Duplicate fields are rejected
before a previous trace can be replaced, instead of silently keeping the last
value. Empty action lists and separate action objects with repeated field names
remain valid.

For a regrade, check the last `audit_snapshot` for each required service.
It must include `audit_data`. An explicit `{}` is valid. If the field is
missing, restore the original trace before retrying. The grader keeps
the previous score until the evidence is available.

For tasks that declare `gmail.sent`, the grader reads the Gmail mock's
`sent_messages` list when `sent` is absent. The converter uses the same
list to check required sends against discarded branches. An explicit
`sent` list wins even when empty. Neither step rewrites the audit.
Regrade existing traces to include previously missed sends.

For tasks that declare `todo.created_tasks`, the grader and converter use
successful `/todo/tasks/create` receipts from `todo.calls` when the list is
missing. An explicit list, even an empty one, takes precedence. Regrade
saved traces to include these receipts. If conversion finds a required
write on a discarded branch, retry the trial with fresh mock services.

### Batch Cross-Task Isolation

In batch mode, each task's deny list also includes other tasks' MCP server names (`claw-eval-mock-<other_task>__*`), preventing one agent from calling another task's mock services.

### Host Memory Isolation

Where the agent-memory OpenClaw plugin is installed and enabled, it registers its tools directly on the gateway instead of through an MCP server, so the `claw-eval-*__*` wildcards above never match them — the same reason the host `memory-core` plugin's `memory_get` / `memory_search` are denied by plain name. Its store persists across tasks, runs, and gateway restarts, which would let one agent read what an earlier task recorded and leave answers behind for the next one. Every task therefore denies all four plugin tools:

| Denied | Provided by |
|--------|-------------|
| `anolisa_memory_search`, `anolisa_memory_get` | agent-memory ≥ 0.2.8 (namespaced names) |
| `memory_observe`, `memory_get_context` | agent-memory (all versions) |
| `memory_get`, `memory_search` | agent-memory ≤ 0.2.7 and OpenClaw's own `memory-core` |

The last row is why both spellings stay in the list: `memory_get` / `memory_search` were the plugin's own read/search names before 0.2.8 and are also the host `memory-core` built-ins, so denying them covers the old plugin and the host backend at once.

#### What the deny list does not cover

`tools.deny` gates the tools the *model* is allowed to call. The plugin also installs two host-side hooks that never pass through that gate — they talk to the agent-memory MCP child directly over stdio:

| Hook | What it does during a benchmark task |
|------|--------------------------------------|
| `before_prompt_build` (auto-recall) | Searches the store for the task prompt and returns the hits as `prependContext`, so the agent reads what earlier tasks recorded without calling a tool |
| `agent_end` (auto-capture) | Writes the last assistant message to the store through `memory_observe` when it matches a trigger phrase, so the agent leaves state behind for the next task without calling a tool |

Neither hook has a configuration knob: `openclaw.plugin.json`'s `configSchema` exposes only `binaryPath`, `userId`, `profile`, `maxReadBytes`, `maxWriteBytes`, `sessionId` and `sessionDir`, so this runner cannot switch them off per task. **The deny list therefore guarantees that the model cannot invoke the host's memory tools; on its own it does not guarantee memory isolation.** A benchmark whose scores must not depend on host memory has to run on a host where the agent-memory plugin is not loaded. That is a host property, not a task property — confirm it in the gateway log, where the plugin writes `agent-memory: plugin registered (...)` once when it loads and `agent-memory: auto-recall injected N memory result(s) for prompt` on every turn it injects. The runner's pre-flight runs `openclaw plugins doctor`, but that reports plugin *load failures*; it is not a presence check for this plugin.

### Implementation

Core logic: `src/ce_runner/tool_injector.py`
- `_build_allowlist()` — constructs `alsoAllow` from task.yaml tools + sandbox tools
- `_build_deny_list()` — constructs the *extra* `deny` entries from other MCP servers
- `_DENY_BUILTIN_TOOLS` — static list of gateway built-in tools to block
- `_DENY_MEMORY_PLUGIN_TOOLS` — static list of agent-memory plugin tools to block
- `_DENY_HOST_TOOLS` — built-ins + memory plugin tools; the deny baseline `build_agent_tools()` starts from

`ToolInjector.configure()` validates `port_offset` (non-negative integer within
TCP bounds), declared mock service ports after offset, and `sandbox_url`
(`http`/`https` URL with a valid host/port and no control characters,
whitespace, userinfo, query, or fragment) before running OpenClaw CLI commands
or updating `openclaw.json`, and derives cross-server `<serverKey>__*` deny
wildcards directly from the already-loaded config snapshot (failing closed on
read errors instead of silently dropping isolation denies). In parallel batch
setup, `ToolInjector.setup_parallel_workers()` validates that every slot's
`sandbox_host_port` and shifted mock service ports stay within `1..65535` with
no same-slot, cross-slot, or mock-vs-sandbox port collisions before mutating
config, and closes any already-constructed `SandboxRunner` instances in reverse
order on mid-setup failures or interrupts.

## Scripts

Inspect tagged batch selections with the offline inventory:

```bash
python scripts/list_tasks.py --prefix T --difficulty hard --tag general
```

`--tag` matches exact case-sensitive string membership in the task's YAML `tags`
list, including inline/block lists, and combines with prefix/difficulty filters.
The inventory and `ce-runner batch` both preserve leading and trailing spaces.
Given `tags: [general]` on T001 and `tags: [' general ']` on T002,
`--tag ' general '` selects only T002.
It does not match substrings or scalar tag fields. Empty selectors fail with a
usage error; no matches use the existing empty-inventory message. Tag filtering
uses the component's PyYAML dependency; default listing remains dependency-free
and preserves its metadata/grouping/order.

When running `scripts/run_integration_test.py` with pytest enabled, choose
a `--report` file separate from `--config`. The script checks for a shared
file, including symbolic and hard links, before trace cleanup.

| Script | Description |
|---|---|
| `scripts/setup_env.py` | One-shot environment setup (see table above) |
| `scripts/configure_model.py` | Configure model API key / base-url / model-id (rejects non-empty values containing leading/trailing or internal Unicode `Cc`/`Cf`/`Cs` characters while trimming outer spaces) See [Base URL masking](URL_REDACTION.md). |
| `scripts/configure_openclaw.py` | Configure openclaw settings for ce-runner (also validates `CE_RESERVE_TOKENS` against control chars and non-ASCII digits) |
| `scripts/run_integration_test.py` | Check `batch_results.json` and `batch_summary.json` in the directory containing the new or updated task traces for each backend. In `--mode both`, both batches must pass. Omitting `--config` defaults to `claw-eval/config.yaml` under this runner directory, while explicit relative `--config` and `--report` paths resolve from the directory where you invoke the script. Validates `--config`, `--report`, and `--tasks-string` (expanding leading `~` when home is available while preserving literal spaces and `./~/...`, and rejecting blank, NUL-byte, directory, non-directory-parent, or path-traversing inputs) before `--cleanup` or task execution. |
| `scripts/run_task_compare.py` | Compare native and ce-runner traces. In `--mode ce-runner --batch`, relative `--tasks-file` paths start in the directory where you invoke the script. For a single task or explicit `--batch --tasks` list, the script exits with status 1 if a requested mode produces no new or updated trace for a task. Validates `--config`, `--tasks-file`, `--sandbox-image`, task names, and batch selectors up front (expanding leading `~` only when a control-free home including Windows `HOMEDRIVE` is available, rejecting unknown/bare POSIX `~user`, preserving literal spaces while anchoring `./~/...`, Windows `~user`, and POSIX `~\...` to cwd, and rejecting Unicode `Cc` control characters before blank checks, directory-only syntax, broken symlinks, non-regular files, symlink loops (`ELOOP`), non-directory parents, or path-traversing values). |
| `scripts/list_tasks.py` | List tasks grouped by prefix (T/M/C) and difficulty |
| `scripts/task_index_map.py` | Print 1-based task index mapping matching `discover_tasks --prefix` + `--range` |
| `scripts/debug_task.py` | Single-task interactive debug with verbose output (trims and `~`-expands task/`--config` paths, validates `--sandbox-image` via the shared image rules before gateway or container setup, rejects blank/invalid `task_id`, `--config`, or `--sandbox-image`, keeps bare-name lookups inside `claw-eval/tasks/`, safely normalizes null/non-string prompts while shell-quoting the ready-banner JSON `curl` payload, and rejects abbreviated long options) |
| `scripts/analyze.py` | Analyze batch trace artifacts. Validates `--config`, `--output-dir`, and non-blank directory overrides up front (`~` home check, Unicode `Cc` control characters, `./~/...` anchoring, and target/ancestor types). With no raw JSONL traces, rebuilds summaries without judge credentials. See [judge credential validation](REPORT_CONFIGURATION.md). |
| `scripts/summarize_results.py` | Summarize batch results. Validates `--input`, `--config`, `--report-dir`, and `--output` up front (blank/control-char/unavailable-home `~`/trailing-separator/target checks before reading inputs) and reports CLI I/O errors cleanly. With `--config`, relative `defaults.trace_dir` (default: `traces`) resolves from the YAML directory. Rejects abbreviated long options. |
| `scripts/compare_session_trace_tokens.py` | Compare session/trace token totals; report missing archives as `missing_session` and missing traces as `missing_trace` while streaming JSONL records, validating `--root`/`--run`/`--csv` paths (including `~`, control chars, and non-directory ancestors) before scanning or writing |
| `scripts/compare_batch_results.py` | Compare recorded task outcomes as CSV, validating `--baseline`/`--candidate`/`--output` paths before reading or writing |
| `scripts/generate_trial_reports.py` | Generate per-trial detailed reports (`~`-expands `--config` and directory paths when home is usable, anchors `./~/...` to `cwd`, rejects blank/control-character/directory/non-directory-ancestor `--config` and `--trace-dir`/`--tasks-dir`/`--output-dir` flags before scanning or writing, and rejects abbreviated long options) See [judge credential validation](REPORT_CONFIGURATION.md). |
| `scripts/prompt_task.py` | Send a prompt to a task agent and print its reply (validates `--config` / `OPENCLAW_CONFIG`, task paths, and `--sandbox-image` before task loading or gateway checks, rejecting Unicode `Cc` control characters ahead of blank fallbacks as well as blank, directory, broken-symlink, non-regular, non-directory-ancestor, `ELOOP`, escaping bare-name, or unavailable-home `~` paths while preserving literal spaces, anchoring `./~/...`, Windows `~user`, and POSIX `~\...`, and rejecting abbreviated long options) |
| `scripts/check_api_key.py` | Test API key connectivity |
| `scripts/check_judge_multimodal.py` | Check whether the configured judge model supports vision input |
| `scripts/check_openclaw_env.py` | Inspect openclaw environment (`--fix` to cleanup) |

Phase 2 of `scripts/run_integration_test.py` checks `pass_hat_N` and, when
present, `pass_at_N` against the requested trials. For example, a task with
one pass and one failure counts toward `pass_at_2` only. If the counts
contradict the trial results, the command exits with status 1. Check that
both batch files come from the same run.

For ce-runner output marked with `"trial_score_sum": "fsum"`, Phase 2
also checks each requested task's `pass_at_1` and `pass_hat_k` when
present. One pass in two attempts gives `0.5` and `0.25`, respectively.
Even if a verdict is missing, those estimates rule out an all-pass task.

For ce-runner batches, Phase 2 also checks `errored` when present. Each
requested task with at least one trial error counts once, even if another
attempt passed. A failed verdict alone does not count as a trial error.

For ce-runner, a task-level `error` means every trial reported an error.
The task counts once toward `errored` even if all trials omit `error`.
Phase 2 rejects a task error if any trial records `null` or an empty
string for `error`. It also rejects a null or empty task error when
all trials report errors. An omitted field alone leaves the error unknown.
For batches marked with `"trial_score_sum": "fsum"`, Phase 2 also rejects a
task error if a trial reports `passed: true` and omits `error`. An explicit
trial error still overrides a stale pass on that attempt.

If the summary includes `mean_pass_at_1`, Phase 2 checks that a whole
number of passing trials can produce that rate. In a single task with
two trials, one pass and one failure give `0.5`. Even if both verdicts
are missing, `pass_at_2=1` and `pass_hat_2=0` still require that rate.

In ce-runner summaries, each supplied summation marker (`trial_score_sum`
or `task_mean_sum`) must be `"fsum"`. Phase 2 names the invalid field and
exits with status 1 even if the summary omits `avg_score`.

Phase 2 checks the requested trials in both backends, including failed
attempts, even without summary totals. Token counts must be nonnegative
whole numbers and elapsed times must be finite and nonnegative. Missing
or null measurements remain valid.

For ce-runner batches with either marker or `mean_pass_at_1`, Phase 2
checks a recorded `total_wall_time_s`. It adds trial durations in file
order, including failed attempts, then rounds to two decimal places.
If a duration is missing or there are unrequested tasks, the known
durations of requested trials give a lower bound on the total.

When at least one marker is present, Phase 2 checks the reported
`avg_score` even when all trials passed.
It averages the unrounded task means, excluding errored attempts and tasks
with no valid trials. It skips this comparison if a non-error score is
missing or the results include unrequested tasks.

With `trial_score_sum` set to `fsum`, Phase 2 also checks each requested
ce-runner task's `avg_score` and `avg_passed` when present. It rounds the
mean of the non-error scores to four decimals before applying the `0.75`
threshold. An all-error task scores zero. If individual scores are missing,
Phase 2 still checks a recorded verdict against the task's saved average
when both fields are available.

Each task needs a distinct, nonblank ID, including extra native matches.
If present, `tasks` and `total_tasks` must count all result rows, and
`trials_per_task` must match `--trials`.

Use JSON booleans for recorded pass flags and strings for error messages.
Only a missing or `null` trial verdict leaves the outcome open. For example,
`"passed": "false"` makes the check fail even if the batch summary claims
all trials passed. Phase 2 also rejects repeated JSON keys in either file.

For `scripts/run_task_compare.py`, pass a single task as a positional
argument. For a batch, use `--batch` with a selector such as `--tasks T001 T002`.
The script rejects a positional task with `--batch` or a batch selector
without `--batch` before starting either backend.

In `scripts/check_api_key.py`, passing any of `--api-key`, `--base-url`, or
`--model-id` enters direct-credential mode and requires all three to be
non-blank (exiting with status 2 instead of falling back to
`claw-eval/config.yaml`); explicit `--config` expands leading `~` only when a
non-blank home directory is available (preserving literal spaces and anchoring
`./~/...`, Windows `~user`, and POSIX `~\...` to `cwd`) and rejects blank values,
control characters, directory-only syntax (`.`, `..`, `~`), directories, trailing
separators, broken symlinks, non-regular files, and non-directory ancestors with
status 2 before probing. When the YAML
config contains a `user_agent_model` section, `scripts/check_api_key.py`
also probes the resolved simulator target: missing or blank `api_key`,
`base_url`, and `model_id` fields in that section fall back to the
corresponding fields in the YAML `judge` section. This preflight fallback
reads only YAML `judge` fields and does not resolve the runner's `JUDGE_*`
environment-variable fallbacks. A config without a `user_agent_model`
section keeps its previous behavior and adds no simulator probe. In
`scripts/check_judge_multimodal.py`, explicit `--config`, `--model`,
`--base-url`, and `--api-key` flags reject blank values with status 1 instead
of falling back to config files, `JUDGE_*` environment variables, or the
default base URL, and `--config` applies the same home-availability, control-character,
and file-target validation before reading YAML or probing.

For example, from `benchmark/claweval-runner`, the following runs a turn against
the configured model. Use a dedicated evaluation gateway: the helper requires a
running OpenClaw gateway, starts a Docker sandbox, configures task tools and
mock services, and restarts the gateway before sending the prompt.

```bash
uv run python scripts/prompt_task.py T001zh_email_triage --prompt "List the available emails."
```

`prompt_task.py` sends its loopback gateway request with ambient HTTP proxies
bypassed (`trust_env=False`), returns only a newly created or changed regular session JSONL
after a successful prompt, using before/after file identity, size and timestamp
snapshots in the selected agent's directory. On exit or startup failure, it terminates
task MCP bridges before cleaning up OpenClaw config and only stops mock services when
mock-service startup was reached. Unchanged historical files and
trajectory files cannot become the response; absent/unreadable fresh evidence
produces a clear diagnostic. The HTTP request still runs when observation is
unavailable. This checks file freshness; concurrent writers sharing an agent
directory cannot be uniquely correlated to a request by these snapshots.

To inspect the task definition without starting services or calling a model,
read `claw-eval/tasks/T001zh_email_triage/task.yaml` instead.

Session conversion writes assistant `usage.input` and `usage.output` as
integer token counts. For example, `"8"` and `8.0` both produce `8`. Missing
counts still default to zero. An invalid count such as `true`, `-1` or `1.5`
stops conversion before it writes a trace. The converter checks the original
JSON digits of decimal counts. For example, `8.0000000000000001` is fractional
even when a floating-point reader rounds it to `8`.

The offline token comparison marks a trial `insufficient_evidence` when any
supplied token count is not a non-negative integer. Other trials still appear
in the summary and CSV. Integer strings and explicit zeros are accepted.
Omitted session totals and cache counters default to zero; a trace-end record
and its aggregate counters remain optional.
A second `trace_start` marks the trial `insufficient_evidence` even if both
IDs and all counts match. The CSV still shows the observed token counts.
Within one run, pairs sharing a session or trace file also receive
`insufficient_evidence`. This applies to both same-stem pairs and worker
copies matched through `session_map.json`.

If a message, tool dispatch, audit snapshot, media load or compaction
appears after `trace_end`, the CSV keeps the observed counts but reports
`insufficient_evidence` even when the totals match.

When `trace_end.total_turns` is present, the comparison checks it against
the number of assistant messages in the trace. A response that calls several
tools counts once. A mismatch adds `trace_end_turns` to the CSV status and
shows the recorded count beside the observed count in the console. The
`trace_end_mismatch` summary counts each affected trial once, even when
token totals also disagree.
A late or repeated session header also yields `insufficient_evidence`.
The CSV keeps the active branch counts for inspection.
Unquoted `NaN`, `Infinity` and `-Infinity` make a session or trace line
invalid even outside token fields. The audit reports `insufficient_evidence`
and keeps counts from other readable lines. If the same constants appear
in `session_map.json`, the audit leaves worker copies unpaired. Same-stem
pairs and quoted text such as `"NaN"` still work.
If a session or trace object exceeds Python's JSON nesting or integer digit
limit, the audit reports the file and line and marks the trial
`insufficient_evidence`. Counts from readable records remain in the CSV.
If a trace contains several `trace_end` records, the audit checks every
supplied count. Repeating a correct count is harmless. A later record
cannot hide an invalid count or a mismatch with the message totals.

The token comparison counts assistant replies in `message` events and
in older session records without a `type` field. If a header or custom
event includes a copy of a reply, that copy adds no turns or tokens.
If a message event in the active session branch or saved trace explicitly
sets `message` to null, an array or a scalar, the audit reports
`insufficient_evidence` and keeps the readable counts. A null `content`
inside a message object does not invalidate its usage.

To catch usage assigned to the wrong assistant reply even when totals
match, run `python scripts/compare_session_trace_tokens.py --per-turn --detail`
from `benchmark/claweval-runner`. The audit compares the active session
branch in converter order against the saved trace in file order. If any
user or assistant message lacks a usable timestamp, the session also
uses file order.

The `turn_usage_mismatch` summary counts trials with a `turn_usage`
discrepancy. Each comparable row gives `mismatched_turns`. For the first
difference it reports the assistant turn number (starting at 1) and both
input/output pairs. The same six fields are appended to `--csv`.
Missing files, incomplete usage or unequal assistant counts leave the
fields blank. Omitting `--per-turn` keeps the original totals report.
The option does not change exit codes.

Use a separate report path such as `--csv reports/audit.csv`. In selected
runs, the audit protects scanned logs, archived sessions, `session_map.json`
and the missing counterparts of traces and sessions. Writing a CSV in one
of those locations could change the next audit, even for a mapped pair.

If a batch keeps the worker's original copy after the second archive copy
fails, keep `session_map.json` with the run. `scripts/compare_session_trace_tokens.py`
uses its relative paths to match otherwise unpaired files for the same task
and trial. Same-stem pairs take precedence. Ambiguous links stay unpaired.
When joining different names, the worker stem `<task>_t<trial>_<suffix>`
and trace stem `<task>_<suffix>` must each have a nonempty suffix.
Worker trial numbers start at one. If two candidate pairs claim the same
task and trial, the audit lists the files separately even when their names
are distinct.
When pairing different filenames, a task ID in the opening `trace_start`
must agree with the map. A conflict leaves both files unpaired. Older
headers without a task ID can still use the map.

If the audit cannot list a run or its `sessions/` directory, it exits
with status 2 before printing totals or replacing the CSV. Restore
directory access and retry. A missing `sessions/` directory still allows
the audit to report traces without an archive.

The token audit writes UTF-8 to stdout so names survive redirected output.
For `--csv`, choose a separate output file. If the destination is a selected
session, trace or session map, even through a hard link or symlink, the
command exits with an error and preserves the input.

Fixed-port per-trial sandboxes attempt stop and force removal when startup
readiness fails or is interrupted, before any handle reaches the caller, and
always close the per-trial Docker client session on creation failure, post-start
failure, and shutdown (even if stop or removal fails). Shutdown also attempts
removal after a failed stop. Cleanup warnings expose unreleased resources and
client-close errors without crashing teardown or masking the primary failure.

### Select tasks for trial reports

Use repeatable `--task-id` to generate detailed reports for only the requested
tasks, including every trial belonging to each task:

```bash
python scripts/generate_trial_reports.py \
  --config claw-eval/config_general.yaml \
  --trace-dir /path/to/traces --output-dir /path/to/selected-reports \
  --task-id C01zh_mortgage_prepay --task-id C01en_mortgage_prepay
```

IDs match the existing trace filename convention: `TASK_ID_TRIAL_ID.jsonl`
resolves to `TASK_ID` by removing its last underscore-separated suffix. Matching
is exact, preserves sorted filename order, and repeated IDs do not duplicate
trials. Surrounding selector whitespace is ignored. Empty or unknown IDs stop
with a usage error before output creation or trial classification. Without
`--task-id`, every discovered trace is processed as before. Only selected trials
can trigger judge calls; existing report files for other tasks are left intact.

To inspect existing trials without a second model request, run
`python scripts/generate_trial_reports.py --no-llm --trace-dir /path/to/traces --tasks-dir /path/to/tasks --output-dir /path/to/reports`.
This mode exports UTF-8 JSON with the recorded status, scores, task metadata,
failure reasons, and execution timing. It omits `failure_classification` and
requires neither judge credentials nor the OpenAI SDK. Classification remains
enabled by default.

If `generate_trial_reports.py` or `analyze.py` cannot list the trace directory,
it exits with status 1 before writing reports. Restore read access and retry.
A readable archive without raw traces still supports offline analysis.

Before writing any reports or calling the judge, `generate_trial_reports.py`
checks each selected trial's output against the selected traces and explicit
`--config` file. If they point to the same file, choose a fresh `--output-dir`.
A name belonging only to an unselected task does not block the export.

When `analyze.py` reads archived reports without a classification, the trial's
`failure_reason` in `report.json` keeps the same explanation as the CSV (up
to two messages of 80 characters each). These messages do not add a failure
category. If no explanation is available, the field stays absent.

Report configuration files for `generate_trial_reports.py` and `analyze.py`
require string keys, including in YAML merge sources. Errors for invalid YAML
identify the file. When calling `resolve_report_configuration()` directly,
pass directory and judge overrides as strings or `None`.

When `--config` is passed to `generate_trial_reports.py` or `analyze.py`,
leading `~` is expanded when a home directory is available (and rejected if
home is unavailable, blank, or contains Unicode `Cc` control characters) while
preserving the original path (without trimming leading or trailing spaces) and
anchoring `./~/...` (plus Windows `~user` and POSIX `~\...`) to the current
directory. Blank values, Unicode `Cc` control characters (including tabs,
newlines, and C1 characters such as `U+0085`), trailing platform path
separators, directory-only syntax (`.`, `..`, `~`), directories, existing broken
symlinks, non-regular files, non-directory ancestors, or NUL bytes are rejected
instead of falling back to repository defaults. Leading `~`
in `defaults.trace_dir`, `defaults.tasks_dir`, and explicit `--trace-dir` /
`--tasks-dir` / `--output-dir` overrides is expanded rather than joined under
the config directory, and rejected when home is unavailable, blank, or contains
control characters. In YAML `defaults.*` and direct overrides, only empty or
ASCII space-only values fall back; values containing control characters
(including tab- or newline-only strings) fail validation.
`generate_trial_reports.py` rejects explicit blank or control-character
`--trace-dir`, `--tasks-dir`, and `--output-dir` flags with status 2, verifies
directory targets and ancestors (plus report output paths) before scanning
traces, checking `--task-id`, or creating output directories, and reports
configuration or filesystem I/O errors without a traceback.

On POSIX systems with an ASCII filesystem encoding, both commands look up
`defaults.trace_dir` and `defaults.tasks_dir` using UTF-8 filename bytes.
When stdout uses ASCII, both commands print report locations in UTF-8.
For a batch named `归档`, `analyze.py` also records `归档` in the `trace_name`
field of `report.json`.

Both report commands use the task's `primary_dimensions` to explain failures.
For example, M016 records a zero communication score under `ignored_dimensions`
and excludes it from the low scores sent as possible causes. Without a primary
list, both commands consider all non-efficiency dimensions. Reanalyzing failed
traces with a primary list refreshes older cached explanations once. Scores
and verdicts stay unchanged.

When generating reports from traces, `analyze.py` checks the saved task and
trial IDs, task name, total score, dimension scores and grade-derived failure
reasons even on a cache hit. For failed trials it also checks the scoring
components, primary dimensions and the first 500 characters of the rubric.
It rebuilds inconsistent fields without requesting
another classification when the trace evidence and judge settings still
match and the classification is valid.

If a cached report exceeds the JSON decoder's nesting limit, `analyze.py`
warns on stderr and rebuilds that report from the original trace. For a
failed trial this can require a new classification. Other valid reports
remain eligible for reuse.

When reading traces, `generate_trial_reports.py` and `analyze.py` require a JSON
boolean in `grading_result.passed`. A missing value or a value of another type
such as `"false"` produces a trial report with `status: "error"`. The scripts skip
classification for that trial and continue processing the remaining traces.

If a native run timed out or otherwise failed, a nonempty
`trace_end.failure_modes` makes the trial report an error, even if the archive
contains a passing grade. Both commands skip classification and discard the
score in the report. Rerun the trial to collect a complete trace.
`grading_result.failure_modes` describes the evaluation and does not invalidate
a completed run. The original trace and batch totals stay unchanged.

Keep one trial per trace file. A second `trace_start` makes both report
commands mark the trial as an error before cache reuse or classification,
even if the headers are identical. Restore the original single-trial trace
and regenerate the reports.

If a trace has a header, it must precede execution, grading and end events.
Otherwise reports reject the grade and the token audit retains the counts
for diagnosis without certifying a match. Headerless archives remain valid.

A trial can receive another grade after `trace_end`. If execution continues
after that marker, both commands report an error instead of reusing the
grade. Check the event order against the original archive before retrying.

In older traces without an end marker, a message, tool dispatch, audit
snapshot, media load or compaction after the last grade makes that grade
stale. Both reports mark the trial as an error even if a summary follows.
Finish the trial and grade it again before regenerating the reports.

When present, `trace_start.task_id` must match the task ID in the filename.
For example, `calendar_week_ab12.jsonl` expects `calendar_week`. A mismatch
marks that trial as an error before either script reuses a score or requests
classification. Older traces may omit the header or its task ID.

If events in one trace file contain different `trace_id` values, both scripts
report an error for that trial even when the task IDs match. The ID must
match in both type and value, as in the token audit. For example, `true`
and `1` conflict. Both scripts skip cached scores and classification for
the affected trial. Keep each trial in its own file and regenerate the
reports. Older events may omit `trace_id`.

Duplicate fields within one trace JSON event, such as two different `passed`
values, also produce a trial error instead of letting the last value win.
Separate `grading_result` events with matching `trace_id` values still use the
last verdict.

Both commands treat a classifier reply with repeated JSON fields as a
classification error. The trial keeps its grade. The disputed category
stays out of the failure distribution, and the next analysis retries
classification for that trial.

Both commands also reject replies marked `length` or `content_filter`,
even when the text parses as valid JSON. The grade stays intact and
the next analysis retries the classification. Existing reports do not
record the finish reason. Use a fresh output directory to recheck them.

## Troubleshooting

`list_tasks.py` supports a custom `--tasks-dir` and `--format json|names`; its default
grouped display stays unchanged. JSON includes task metadata and `directory_name`.
Top-level fields can share a common indentation in `task.yaml`. Nested fields
with the same names do not override the inventory metadata. With `--tag`, a task
whose YAML cannot be loaded (for example a nested duplicate key) is skipped with
a warning, like other unreadable task metadata.
Names mode emits exact directory names for `--tasks-file`, including when a YAML's
`task_id` differs from its directory. If a name contains a Unicode `Cc` control character
(including a tab), a backslash or a drive prefix such as `T:`, batch rejects the
selection. Names mode exits with status 2 before writing any rows in these cases.
Use JSON to inspect the original directory names. Empty selections produce `[]` JSON or an empty
names stream. All three formats write UTF-8, so the default grouped listing
can print Unicode task IDs even when redirected to an ASCII stream.
Both `scripts/list_tasks.py` and
`scripts/task_index_map.py` expand leading `~` in `--tasks-dir` only when a
non-blank, control-free home directory is available (preserving literal spaces
and anchoring `./~/...` to the current directory), exit with status 2 on blank,
NUL-byte, or Unicode `Cc` control-character `--tasks-dir` values instead of
scanning the current working directory, and reject non-directory `--tasks-dir`
targets or ancestors. `scripts/task_index_map.py` also exits with status 2
without printing an index if `--prefix` is blank or contains Unicode `Cc`
control characters.

`scripts/list_tasks.py`, `scripts/task_index_map.py`, `scripts/compare_batch_results.py`,
`scripts/configure_model.py`, `scripts/run_task_compare.py`, and `scripts/check_openclaw_env.py`
report a failed stdout write (for example a closed pipe such as `| head`) as
`error: cannot write <output>: ...` on stderr and exit 1 instead of
`Exception ignored` / `BrokenPipeError` shutdown messages and exit status 120,
while keeping their existing exit codes when stdout works.

```bash
python scripts/list_tasks.py --tasks-dir ./custom-tasks --prefix T --format json
python scripts/list_tasks.py --tasks-dir ./custom-tasks --difficulty hard --format names > selected-tasks.txt
uv run ce-runner batch --tasks-dir ./custom-tasks --tasks-file selected-tasks.txt --config claw-eval/config.yaml
```

When given a parent directory, `scripts/analyze.py` and `scripts/summarize_results.py` select
the child with the most recently modified `batch_results.json`. Ties favor the newer directory,
then the lexicographically greatest directory name. A newer single-task run or unfinished batch
without that file does not hide completed batch results. A configured `defaults.trace_dir` can name a batch directory or its parent;
relative paths are resolved from the configuration file's directory. `--input` remains an
exact file selection for `summarize_results.py`.

`scripts/analyze.py` saves reports under `<output-dir>/<trace-name>/`.
For example, using `--trace-dir . --output-dir results` from a batch directory
named `run-01` writes to `results/run-01/`. With `--trace-dir ..`,
the name comes from the parent directory. A filesystem root has no batch name
and is rejected.

Before generating reports, the command checks whether any planned file would
overwrite the selected config, batch results, batch summary or a trial trace.
Both `analyze.py` and `generate_trial_reports.py` also protect the task
definitions they read, including a `task.yaml` linked to a local JSON file.
If it finds a conflict, choose a different `--output-dir` and retry. You can
still export alongside the inputs when the paths are distinct. An in-place
`batch_summary.json` stays where it is.

After a resume or retry, `scripts/analyze.py` checks `batch_summary.json` against
`batch_results.json` before generating reports. If the task count, tasks with
errors, or tasks passing any or all trials disagree, the command exits with
status 1 and names the conflicting field. Let the batch finish or restore
matching files from the same run before trying again. Archived batches can
still omit the summary or individual counters.

If the archive has no `batch_summary.json` but the destination already has
one, use a fresh `--output-dir`. Analysis stops before writing any reports
rather than leaving another batch’s metrics beside the new results.

`scripts/analyze.py` reports malformed task metadata that prevents loading a
selected task YAML (invalid YAML syntax, duplicate keys, or invalid UTF-8) as
a single diagnostic and exits with status 1 instead of an uncaught traceback.
`scripts/prompt_task.py` handles those parse errors plus a non-mapping root or
a missing/blank `task_id` the same way. Validation happens before any trial
report is written or any gateway request is made.

You can still export in place. If `summary.txt`, `summary.csv` or
`report.json` already exists, it must be a regular file with no other
hard links. A symbolic link or a directory at any of these paths also
stops analysis before it writes reports. Choose a fresh `--output-dir`
to keep linked files intact.

The analyzer finishes writing the three aggregate reports and any copy
of `batch_summary.json` before replacing previous files. Allow space for
the new files and backups of reports that might need restoring. A write
or backup error leaves the previous aggregates intact. If a replacement
fails, the analyzer restores earlier files and removes newly created ones.
If recovery fails, check the affected filenames and backup directory in
the error message before trying again. A cleanup warning identifies a
temporary directory to inspect and leaves the export status unchanged.

If you press Ctrl+C during publication, the analyzer rolls back a partial
set and propagates the interrupt. Once the final rename succeeds, it keeps
the complete new set. If you interrupt recovery itself, inspect the backup
directory named on stderr before retrying.
Each replacement is atomic per file. After a process crash, rerun the
export to refresh the whole set.

When the summary specifies `trials_per_task` as N, the analyzer checks
`pass_at_N`, `pass_hat_N` and `mean_pass_at_1` against the range allowed
by the recorded trials. A missing or null verdict leaves that attempt
undecided. For example, with one pass and one unknown, the task counts
toward `pass_at_2`. With one failure and one unknown, it cannot count
toward `pass_hat_2`. An errored trial counts as an attempt but cannot
pass, even if it retains a positive verdict. The counts must also fit
the same tasks. For example, if one task has both a pass and a failure,
`pass_at_2` must exceed `pass_hat_2` by at least one. Any reported count
also constrains the possible mean for the remaining unknown trials.

For a nonempty batch with N trials per task, the analyzer checks
`mean_pass_at_1` against the nearest whole number of passes allowed by
the recorded trials and counters. It allows floating-point rounding at
either bound. With one failure and one unknown in a two-trial batch,
only `0` and `0.5` are possible, even if the summary omits the other
pass counters.

When `batch_summary.json` reports `errored` tasks, each errored task must
have at least one non-passing attempt even when its trial rows were archived.
The analyzer therefore caps the remaining possible passes and all-pass task
counts for tasks without trial rows. For one errored task with two trials,
`mean_pass_at_1` cannot exceed `0.5` and `pass_hat_2` cannot be `1`, even if
`pass_at_2` can still be `1` through the task's other attempt.

When `trials_per_task` is present, each supplied summation marker
(`trial_score_sum` or `task_mean_sum`) must be `"fsum"`. Any other value
stops export even if the batch summary omits `avg_score`.

With `trials_per_task` and a runner summation marker (`trial_score_sum`
or `task_mean_sum`), the script checks `avg_score` even if pass flags or
`mean_pass_at_1` are missing. It averages the task means when every task
has trial rows and every non-error trial has a score. For unmarked archives
it still requires `mean_pass_at_1` and known pass counts. New summaries record
`"trial_score_sum": "fsum"`. The runner and analyzer use `math.fsum`
within each task so reordering attempts cannot flip the task verdict
at the four-decimal pass boundary. The analyzer uses the original
built-in `sum` for summaries without this field.

With `"trial_score_sum": "fsum"`, the analyzer also checks each task's
reported `avg_score` and `avg_passed` against its own non-error trials.
Both the analyzer and integration Phase 2 accept a missing or null
`task_score` as unknown. A supplied score on a non-error trial must be
a finite JSON number, even if another trial has no score. For example,
use `0.0` for a zero grade. The string `"0.0"` fails validation.

If a task has trial rows and every trial reports an error, the runner
records `avg_score` as `0.0` and `avg_passed` as `false`. The analyzer
rejects a conflicting value before export.

In these runner archives, a timeout followed by a successful retry still
counts toward the batch's `errored` total. The task's own `error` must
be clear because at least one attempt ran without an error. If a trial
records `"error": null` or an empty string, the analyzer rejects a
task error before replacing reports, even when another trial omits
`error`. If the task explicitly reports no error, the analyzer rejects
that value only when every trial records an error.

A retained task error means every attempt failed, even if the archive
omits trial rows or their `error` fields. The task counts once toward
`errored` and has zero passes. Its attempts stay in the pass rate
denominator, but the task contributes no score to the batch average.
If a trial with no `error` field claims a pass, resolve the conflict with
the task error before exporting. A batch error count alone does not
imply that every attempt failed.

The runner rounds the mean to four decimal places before applying the
0.75 cutoff. If trial rows or individual scores were removed, the analyzer
still checks that `avg_passed` agrees with the saved `avg_score` when both
are present. For example, `0.7499` requires `false` and `0.75` requires
`true`. Missing fields stay unknown.

In the same runner archives, a task with N trial rows and C passes reports
`pass_at_1` as C/N and `pass_hat_k` as (C/N) raised to the Nth power.
The two estimates must fit the same whole number of passes, even if some
verdicts are missing. For example, one pass in two attempts gives 0.5 and
0.25. An error counts as an attempt and cannot pass. The analyzer uses
the remaining possible counts when checking the batch totals. When only
the estimates survive, `trials_per_task` supplies N. Without either source,
the task starts with zero to N possible passes. Each reported error task
still needs at least one non-passing attempt.

If a task has no trial rows, the analyzer still checks the pass metrics
but skips recomputing `avg_score`. A task's rounded average cannot recover
the exact mean used in the batch score.

New summaries also record `"task_mean_sum": "fsum"`. The runner and
analyzer use `math.fsum` across unrounded task means so grader completion
order does not change the batch score. They skip tasks with no valid
trials and round the final average to four decimal places. Keep the
original order in `batch_results.json` for older summaries without this
field. Their averages used sequential addition in file order, even when
`trial_score_sum` was present.

If `batch_results.json` is an empty array, a runner summary with
`trials_per_task` and either summation marker set to `"fsum"` has no pass rate.
When present, `mean_pass_at_1` must be `null` and `avg_score` must be zero.
A recorded `total_wall_time_s` must also be zero.
The analyzer rejects a conflicting summary before exporting any reports.

For nonempty batches with `trials_per_task` and either `mean_pass_at_1`
or an `"fsum"` marker, the analyzer checks a recorded `total_wall_time_s`
before export. It adds known trial times in file order, including failed
trials, and rounds the sum to two decimal places. If a task lacks trials
or a duration is missing, this sum is a lower bound. With complete times,
the total must match exactly and appears in `report.json` as `summary.total_time_s`.

Both summary tools reject repeated JSON fields in batch results before
writing output. The analyzer checks the batch summary too. Keep one value
per field so a second pass flag cannot silently replace a failure.

In `batch_results.json`, use JSON booleans for each task's `avg_passed` and
trial's `passed`. Missing or `null` values remain unknown. Both summary tools
reject other values, such as `"false"` or `1`, before writing reports. Correct
the field named in the error and rerun the command.

Both tools check trial usage before replacing a report. Use nonnegative
whole numbers for `input_tokens` and `output_tokens` (`8.0` is accepted)
and finite nonnegative seconds for `wall_time_s`. Omit unknown values or
use `null` to display `N/A`. A measured zero stays zero.
Both tools check token counts using the digits in `batch_results.json`.
For example, `8.0000000000000001` is fractional and stops the export,
while `9007199254740993.0` contributes exactly `9007199254740993` tokens.

In both tools, the table and CSV keep extra digits for Task Score, Avg Score,
Pass@1 and PassHatK when rounding would make a different value look like
`0`, `0.75` or `1`. For example, a failing average of `0.7499` stays
`0.7499`. Timing columns keep their usual formatting.

Task and trial pass percentages normally use one decimal place. If rounding
would hide a pass or failure, both summary tables and `report.json` keep
extra digits. For example, 2,000 passes in 2,001 trials show as `99.95%`
in the table and `99.95` in `trial_pass_rate`.

When trial rows or their `passed` fields are missing, `scripts/analyze.py`
can still count the task's attempts and passes in `summary.txt` and
`report.json`. This requires `trials_per_task` and `"trial_score_sum": "fsum"`
in the batch summary. If the batch counters or mean determine one possible
number of passes, the analyzer uses that total. For example, with two tasks
and two trials each, `pass_at_2=1` and `pass_hat_2=1` mean two passes in
four attempts. Otherwise the analyzer uses exact counts from task errors or
estimates where possible and counts retained rows and explicit passes elsewhere.
Individual verdicts stay unknown. `scripts/summarize_results.py` continues
to count only retained rows and explicit passes.

If a task has an error, `scripts/summarize_results.py` and `scripts/analyze.py`
show `ERROR` in the Overall column and exclude the task from the pass count,
even if it retains successful trials. In `report.json`, `overall_passed` is
`null` for that task. Scores and individual trial results stay unchanged.

In text summaries, both commands keep multiline task names and failure
reasons under their column headings. Blank cells on continuation lines
belong to the same trial. Tabs expand to eight-column stops measured from
the start of each cell. CSV retains the original cell values.

A failed trial can record an explicit `"trace": null` in `batch_results.json`
instead of omitting the key. Both summary tools treat it like a missing trace,
keeping the trial with an empty Trial ID, its verdict and its failure reason in
the table, CSV and `report.json`. Other non-string `trace` values remain
invalid. Both commands identify the task and trial by zero-based index
before generating reports or replacing previous output.

When you summarize a POSIX archive on Windows, keep paths such as
`//work/T001_abc123.jsonl` in the `trace` field. Both tools use
`T001_abc123.jsonl` to find the saved report, preserving Trial ID
`abc123` and any matching failure classification.

After regrading, use reports from the same run as `batch_results.json`.
Both summary tools omit a saved failure reason if the task score or any
shared dimension score differs, even when both grades failed. The trial
keeps its current scores and verdict. Missing scores in older reports do
not count as mismatches.

If a retry now has `passed: true`, only a saved report with `status: "succ"`
matches it. An earlier missing-grade message or a classification without a
status no longer appears beside the pass or in the failure distribution.
Trials without a verdict can still use those archived diagnostics.

If multiple archived reports name the same trace, both summary tools
ignore conflicting copies. JSON booleans and numeric scores such as
`true` and `1` conflict, including in nested fields. Reordering object
keys or writing `1.0` for `1` does not change the diagnosis.

When `scripts/analyze.py` or `scripts/summarize_results.py` loads trial
reports, a report that raises `OSError`, `ValueError` or `RecursionError`
is skipped with a `Skipping <path>: <error>` warning on stderr. This
includes invalid UTF-8, duplicate fields and deeply nested JSON metadata
(`RecursionError`). Malformed JSON is skipped without a warning. Other
readable reports in the same directory are still loaded and included in
the summary.

If listing the report directory fails, both commands exit before replacing
the summary. Check directory permissions and retry. A missing optional
`--report-dir` still produces a warning and allows a batch-only summary.

In table and CSV summaries, the Trial column uses the recorded trial numbers
when each trial in a task has a distinct positive integer number. With
`--retry-failed`, a task can therefore start at #2 while trial 1 is pending.
For a completed batch with `trials_per_task` and `"trial_score_sum": "fsum"`,
`analyze.py` checks numbered tasks before replacing an export. Each must
contain every number from 1 through `trials_per_task` exactly once, in any
order. If the check fails, restore the matching results and summary.
Unnumbered tasks and older archives retain the file-order fallback from #1.
`summarize_results.py` still uses that fallback for invalid numbers.
In `report.json`, each trial's integer `trial` field uses the same number.
The separate `trial_id` remains the trace suffix and may be empty.

The summary commands and integration checks reject two non-error trials
that use the same recorded trace path (`trace` or `trace_file`), even when
their trial numbers differ. Restore the original rows before exporting.
The check works offline. Distinct directories may contain identically
named traces, and older trials can still omit the path.
If a saved report's filename and task ID match multiple trials, both
summaries keep the grades but omit that diagnosis from the rows and
failure counts. Without a task ID, the filename must be unique across
tasks. Export the runs separately to recover their individual diagnoses.

To validate a batch and discard the rendered summary, pass the exact platform
null device name to `--output` (`/dev/null` on POSIX, `nul` on Windows).
This does not allow other devices or links to the null device.

When using `summarize_results.py --output`, choose a file separate from the selected batch,
the configuration used to locate it, and any loaded trial reports. The command rejects
links to those inputs too. You can still replace an existing summary.
On POSIX systems where Python uses an ASCII filesystem encoding, the script
uses UTF-8 filename bytes for a configured `trace_dir` and displays UTF-8
output filenames in the write confirmation.

| Issue | Fix |
|---|---|
| `uv` command not found after setup | `python -m pip install --upgrade uv` (rerun setup) |
| `command not found: ce-runner` | use `uv run ce-runner ...` instead of bare `ce-runner` |
| Gateway service disabled / not installed | rerun `python scripts/setup_env.py` (auto installs and starts) |
| Gateway running but unreachable | `openclaw gateway restart` |
| Docker permission denied | `sudo usermod -aG docker $USER && newgrp docker` |
| Sandbox image build slow / fails on TUNA | already handled — setup patches the Dockerfile to official PyPI; restore via `Dockerfile.agent.bak` if needed |
| Environment polluted | `uv run python scripts/check_openclaw_env.py --fix` |
| Mock services port conflict (9100–9116) | `ss -tlnp \| grep 91` to locate, then kill |
