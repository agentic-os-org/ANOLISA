# terminal-runner

[中文版](README_zh.md)

This guide explains how to test terminal-bench tasks via the [harbor](https://github.com/harbor-framework/harbor) platform, focusing on two implementation approaches — **Installed mode** and **External mode** — their differences, trade-offs, and usage.

---

## Two modes, two support paths

[harbor](https://github.com/harbor-framework/harbor) runs agent evaluations inside Docker containers. It supports two ways to supply the agent:

### Installed mode — harbor native

Built into harbor. The agent implements an `install()` method — harbor calls it during `setup()` to automatically install the agent inside the container at runtime (e.g., Node.js + openclaw via nvm). The Docker image stays clean; installation happens on every trial.

```bash
harbor run --agent openclaw ...
```

- **Who supports it:** Harbor out of the box via `--agent <name>`.
- **Cost:** Agent is re-installed every trial (adds setup time).

### External mode — harbor's extensibility API

Harbor provides `BaseAgent` + `--agent`, an interface that lets you plug in any agent running outside the container — a host CLI, a remote agent behind an HTTP service, anything. The external agent communicates with the container through `environment.exec()`.

```bash
harbor run --agent-import-path external_agent.openclaw_external_agent:OpenClawExternalAgent ...
```

- **Who supports it:** Harbor's `BaseAgent` API. Anyone can implement an external agent.
- **Advantage:** Install the agent once on host, skip per-trial install overhead. No runtime inside the container.

### This repo

A **working demo** of external mode, using OpenClaw as the host-side agent:

```
OpenClaw (host LLM) <-> OpenClawExternalAgent (router) <-> Harbor Docker container
```

The same pattern works for Claude Code, Codex, or any agent CLI.

---

## Install OpenClaw on host

External mode runs the agent CLI on the host. For this repo's `openclaw_external_agent`, that means the `openclaw` CLI on your host PATH. If you write your own `xxx_external_agent.py`, install the corresponding agent CLI instead.

```bash
# Requires Node.js >= 22.19 (Node 24 recommended)
npm install -g openclaw
openclaw --version
```

See [OpenClaw docs](https://github.com/openclaw/openclaw) for API key and model setup.

---

## What's inside

```
terminal-runner/
├── external_agent/
│   ├── __init__.py                  # Package marker (no imports — lazy loading)
│   └── openclaw_external_agent.py   # External agent adapter (extends harbor BaseAgent)
├── scripts/
│   └── setup.sh                     # Clone harbor upstream + dataset, install harbor
├── .gitignore
├── LICENSE
├── README.md
└── README_zh.md
```

### What's NOT here (cloned by `setup.sh`)

- `harbor/` — upstream harbor framework
- `dataset/` — terminal-bench task dataset

---

## Quick start

### Prerequisites

- Python ≥ 3.12
- Docker ≥ 24 with the **compose v2 plugin** (`docker compose version` must work)
- Node.js ≥ 22.19 + `openclaw` CLI on host PATH (external mode only)
- `git`, `git-lfs`

### Install

```bash
git clone https://github.com/agentic-os-org/ANOLISA.git anolisa
cd anolisa/benchmark/terminal-runner
./scripts/setup.sh -h
./scripts/setup.sh
```

`-h`/`--help` prints the options and environment variables without touching the
filesystem. Unknown arguments (including mixed forms such as `--help --bogus`)
exit with status 2.

`setup.sh` does:
1. Checks Python version — if < 3.12, auto-detects and initializes conda (an already initialized `conda` shell function, `conda` on `PATH` or `CONDA_EXE` via `conda info --base` / `conda shell.bash hook`, or standard Miniconda/Anaconda/Miniforge/Mambaforge/`/opt/conda` locations) and creates a 3.12 environment if absent (env name configurable via `CONDA_ENV_NAME`, default `terminal-runner-py312`; names are matched literally, so `01` and `1` are distinct)
2. Creates a Python virtual environment at `.venv/`
3. Clones harbor upstream → `harbor/` if needed and selects `HARBOR_REF` (default `v0.15.0`)
4. Clones the dataset (via Git LFS) from HuggingFace → `dataset/` if needed and selects `DATASET_REF` (default `main`)
5. Installs Harbor with `.venv/bin/python -m pip install -e` after both checkouts succeed

Before touching either checkout, setup checks `.venv/pyvenv.cfg`,
`.venv/bin/activate`, pip and the virtual environment's Python version.
If `.venv` uses Python below 3.12, recreate it with Python 3.12 or newer.
For missing pip, run `.venv/bin/python -m ensurepip --upgrade` and retry.
Setup uses the environment's pip even if another pip is on `PATH`.
Third-party conda and `.venv` activation hooks run with `nounset`
temporarily relaxed and restored immediately afterward, while non-zero
activation failures still abort setup.

Rerunning setup selects both refs in existing repositories. Existing clones fetch
tags when the origin is available; locally cached refs can work when fetch fails.
An unavailable ref or conflicting local edit stops setup before pip installation
and prints the checkout error. Resolve local edits or choose an available ref,
then rerun setup; checkout never forces away your edits.

> **Note:** Harbor is pinned to a specific release (`v0.15.0`) for stability. Override with `HARBOR_REF` if needed.

Override sources:

```bash
HARBOR_URL=git@github.com:your-fork/harbor.git \
HARBOR_REF=v0.15.0 \
DATASET_URL=https://huggingface.co/datasets/<org>/<dataset> \
DATASET_REF=main \
  ./scripts/setup.sh
```

---

## Usage

### External mode (this repo)

```bash
source .venv/bin/activate
export PYTHONPATH=$(pwd)

harbor run \
  --agent-import-path external_agent.openclaw_external_agent:OpenClawExternalAgent \
  -p dataset/nginx-request-logging \
  -m openai/qwen3.6-plus \
  --agent-env OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --agent-env OPENAI_API_KEY=sk-xxxxx
```

The external agent applies `-m` to the trial profile. It accepts either a model
name or an object with `primary` and `fallbacks` in the host's
`agents.defaults.model`. For an object, the trial overrides `primary` and keeps
the configured fallbacks. It also overrides the selected agent's model if set;
other agents and the host configuration are unchanged.

When OpenClaw (for example, 2026.4.14) rejects `--model` before the first turn,
the runner retries without that flag and uses the trial profile for the chosen
model. Other errors do not trigger this compatibility retry.

Provider overrides read `<PROVIDER>_BASE_URL` and `<PROVIDER>_API_KEY` from
`--agent-env` (or the host environment). When `<PROVIDER>_API_KEY` is provided
without `<PROVIDER>_BASE_URL`, the runner updates or restores that provider's
host `openclaw.json` entry if it defines a `baseUrl` (ensuring the requested
model is listed), while bundled providers absent from host `openclaw.json` rely
on `<PROVIDER>_API_KEY` in the trial environment without synthesizing a
`baseUrl`-less entry. When host `models.json` is copied into the trial profile,
overridden providers are synced from the trial `openclaw.json` entry or evicted
if absent so stale cached credentials or endpoints cannot override the trial.

If the host provider has no key and the trial supplies both the URL and
key, declared models still inherit the provider's `api` (for example,
`anthropic-messages`). A model's own `api` takes precedence. The runner
leaves the host provider's URL and headers out of this trial configuration.

The external agent uses the latest nonblank `meta.agentMeta.sessionId`
returned by OpenClaw for the next `--session-id` and for per-round usage.
If a later reply switches IDs, only the new transcript supplies token counts.
A missing ID leaves the current selection unchanged. Harbor's
`openclaw.session_id` still describes the final reply when available.
When an ID is known, the matching session JSONL must be present
to include `session_tokens` in the trial metadata. If no turn returns an ID,
the runner uses the newest regular session JSONL in the trial profile.
It ignores `*.trajectory.jsonl` files even if they were written later.
If multiple sessions share the newest timestamp, usage is omitted.
If the selected transcript has no usable rounds, the runner omits usage
instead of borrowing it from an older session.
If the selected transcript contains conflicting session headers, or a header
for a different session than the requested ID, the runner omits `session_tokens`
rather than combining or misattributing usage. Repeated headers for the same
session remain valid.

When OpenClaw shortens a tool result it can replay later messages with new
IDs. For transcripts with `parentId` links, the runner counts only the path
from the root to the last entry. Tool results and metadata can connect
rounds. If an entry ID is missing or repeated, a parent cannot be resolved
to an earlier entry, or an unlinked round mixes with linked entries, the
runner omits `session_tokens`. Flat logs still use file order.

Only assistant messages count toward model usage. The runner also accepts
older records without a `message.role` field. It skips malformed records
and messages with any other role without changing totals or input deltas.
If a JSON object repeats a field used to identify a round or count tokens,
the runner skips that record. A later valid record with the same event ID
can still count. For flat logs, repeated nonblank event IDs count only once.
Missing, empty or whitespace-only IDs do not identify a replay, so each
such round counts independently.
Each round needs a positive whole number for `totalTokens`. When present,
`input` and `output` must be non-negative whole numbers. Missing counts default
to zero. Totals sum input and output across accepted rounds, and input deltas
compare consecutive accepted rounds. If none qualify, the runner omits
`session_tokens`.

### Installed mode (harbor built-in)

In installed mode, harbor's built-in `openclaw` agent runs OpenClaw **inside** the
container (auto-installed via nvm + npm).  The built-in agent only supports a
fixed set of providers (`openai`, `anthropic`, `nvidia`); use the `openai`
provider with `OPENAI_BASE_URL` / `OPENAI_API_KEY` for any OpenAI-compatible
endpoint (e.g. DashScope).  Qwen models do not support thinking mode, so pass
`--agent-kwarg thinking=off`.

```bash
source .venv/bin/activate

harbor run \
  --agent openclaw \
  -p dataset/nginx-request-logging \
  -m openai/qwen3.6-plus \
  --agent-env OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --agent-env OPENAI_API_KEY=sk-xxxxx \
  --agent-kwarg thinking=off
```

### How it works (per iteration)

1. Spawns `openclaw --profile <trial-profile> agent --local --json --message ...` on host
2. Streams stdout/stderr with heartbeat + three safety guards (total-timeout, no-output timeout, stdout cap)
3. Extracts bash commands from OpenClaw's response (toolCall or fenced `bash` code blocks)
4. Executes each command in the harbor container via `environment.exec()`
5. Feeds the results back to OpenClaw for the next iteration
6. Stops when OpenClaw outputs `TASK_COMPLETE` or `OPENCLAW_MAX_ITERATIONS` is hit

If a shell fence starts with one to three spaces, the runner removes up
to that many leading spaces from each command line. This lets a here-document
end at the left margin while preserving extra indentation in its body.

When a fenced shell command spans reply blocks, the runner preserves blank
lines and whitespace-only rows in the command. For example, a here-document
can include an empty line between mail headers and the message body.

For both shell fences and `exec` calls, the runner checks for a blank
command without trimming the command sent to Harbor. An escaped space
at the end of a file name remains part of the last shell argument.

For an inline Markdown link, the runner checks the visible label for
completion. A link such as `[report](logs/TASK_COMPLETE.md)` leaves the trial
open. A `TASK_COMPLETE` in the destination or link title is only a reference.
The same applies to single-line reference definitions such as `[log]: logs/TASK_COMPLETE.md`.

A crossed-out marker such as `~~TASK_COMPLETE~~` leaves the trial open.
A later `TASK_COMPLETE` outside the strikethrough can still finish it.

The agent can emphasize a negative status with underscores. Both `TASK_COMPLETE: _false_` and `TASK_COMPLETE: __no__` keep the trial open.
Status assignments such as `TASK_COMPLETE: 0`, `TASK_COMPLETE: null` and `TASK_COMPLETE = no` leave the trial open.
In JSON, blank lines on either side of the colon in `{"TASK_COMPLETE": false}` also leave the trial open.
A zero at the end of a sentence also leaves the trial open, as in `TASK_COMPLETE: 0. Still testing.`
If the agent mentions a previous refusal and then confirms completion on the
same line, the later marker counts. For example, `I could not report TASK_COMPLETE
earlier. Tests passed. TASK_COMPLETE` ends the trial after a command has run.

A line break within a refusal such as `I cannot report TASK_COMPLETE yet`
does not end the trial. This applies to a wrap before or after `report`
within one paragraph. A separate paragraph can still confirm completion.

The external agent ignores `TASK_COMPLETE` and fenced shell examples inside
HTML comments. A comment can start after visible text on the same line and
continues until `-->` or the end of the reply. Inside a shell fence, `<!--`
and `-->` remain part of the command, including in here-documents.

A successful CLI exit without a JSON reply on either stream stops the trial with an error.
The runner skips a whole log object or array when it has a trailing comma
or exceeds the JSON decoder's integer or nesting limit, even across lines.
An earlier reply inside that record cannot finish the current turn.
The no-output timeout permits one retry when neither stream contains an agent reply.
If several metadata records arrive before the timeout, the retry uses the first
usable `meta.agentMeta.sessionId`. A startup log with an empty ID cannot
hide a later session ID.
If the guard fires after a reply arrives on stderr, the trial fails and retains
the reply for diagnosis. The runner neither resubmits that turn nor runs its commands.
A valid reply with no command on a normal exit can still prompt another turn.

Blank payload text and empty content lists alone do not count as a reply.
For example, a whitespace-only payload on stdout cannot hide an abort on
stderr. A tool call in a payload, `meta.toolCalls` or `meta.tool_calls`
counts without text if it has a nonblank `name` or `function.name`.
A call ID or arguments alone do not count as a reply.

For shell fences and completion markers, the runner reads
`meta.finalAssistantVisibleText` first, then visible payload text or text
blocks. It falls back to `meta.finalAssistantRawText` only when both sources
are blank or absent. This keeps a raw draft from overriding the visible
answer or the final message recorded in Harbor.

When OpenClaw emits several JSON objects, the runner takes the first
explicit failure or usable reply, checking stdout before stderr. A message
containing only `isError: true` payloads cannot hide an abort or a later
reply, even if metadata repeats the diagnostic. If the only response is
an `isError: true` payload with text, the no-output guard still treats it
as a reply and does not retry the same prompt.

If a payload repeats `isError`, any `true` value marks that payload as a
diagnostic. Other payloads in the same reply can still supply commands
or confirm completion.

A zero CLI exit code does not guarantee a successful turn. The external agent
fails the trial if the reply sets `meta.aborted` to `true`, reports `error`,
`aborted` or `length` in `meta.stopReason`, or supplies a nonempty `meta.error.kind`
string. A `length` stop means the model reached its output limit, so even a
complete JSON envelope can contain an unfinished answer.
It records the reply and earlier command results in the trial metadata without
running commands from that turn or accepting `TASK_COMPLETE`.

If the same JSON reply repeats a status field, any explicit failure still
stops the trial. For example, a second `stopReason` of `stop` cannot clear
an earlier `length`. Harbor records the failing reason and keeps the original
CLI output for diagnosis.

Output collection continues after the direct OpenClaw process exits until both
stdout and stderr reach EOF, subject to the same timeout and stdout-size guards.
This also bounds waiting when a descendant keeps a pipe open. Trailing output is
retained while those limits permit it. The total-timeout guard is
`max(OPENCLAW_TIMEOUT, 600)` seconds; the no-output guard applies only while no
stdout has been received.

When a guard fires, the runner logs the reason, stops collecting output
and closes its pipe readers. It stops the running OpenClaw process and, on
POSIX, attempts to stop its dedicated process group. A total timeout or output
limit fails the turn even if the direct process already exited successfully.
The runner retains captured output for diagnostics and skips commands from
that turn. Existing nonzero exit codes are preserved.

If Harbor cancels a trial during an OpenClaw call or its retry, the external
agent stops that call and waits for the worker to finish cleanup before
propagating cancellation. A call still queued for a worker is skipped.

During `setup()`, host `docker ps` and `docker inspect` calls are bounded by
`DOCKER_INSPECT_TIMEOUT` (default 30 seconds). If a Docker CLI call times out
or `setup()` is cancelled, the runner terminates and reaps the subprocess (and
its POSIX process group) before reporting the timeout or propagating
cancellation. Non-UTF-8 bytes in `docker inspect` image or workdir output are
decoded with replacement characters instead of failing setup.

### Command feedback limits

The runner sends command results as one `--message` argument of at most
131,071 UTF-8 bytes. When OpenClaw echoes prompts in `meta.finalPromptText`,
the runner counts JSON escapes against the limit of the stream carrying the
reply (`OPENCLAW_MAX_STDOUT_BYTES` or `OPENCLAW_MAX_STDERR_BYTES`). It reserves
the previous reply's non-prompt bytes, then uses up to seven eighths of the
remaining space for feedback. This leaves room for a longer next reply.
Larger increases can still hit the limit.
If a diagnostic on the other stream repeats the same prompt, the runner
uses the selected reply's stream limit and JSON escaping to size the next
message. When a log and the reply both echo the prompt on that stream,
the runner shares the budget across the copies and allows for Unicode
escapes if either copy uses them.

For each command the next turn receives up to 2,000 characters of stdout
and 500 of stderr, including any omission marker. The runner takes both
ends from the original output so the final diagnostic can reach the agent
even if it falls outside the prefix saved in `harbor_executions`.

For NUL-delimited output such as `find . -print0`, the follow-up prompt
shows each NUL as `␀` (U+2400) so adjacent file names stay separate.
The saved stdout and stderr prefixes in `harbor_executions` keep the original
NUL characters.

The runner marks omissions with `[truncated]` and keeps the start and end
of shortened fields. If even the labels take too much space, it keeps both
ends of the batch. The records in `harbor_executions` retain their usual limits.

### Per-trial isolation

Each trial uses a fresh `~/.openclaw-<profile>` directory. If the name derived from the Harbor session ID is already in use, the runner leaves that path untouched and allocates a unique profile. Check `openclaw_profile_dir` in the trial metadata to locate the files after a run.

The runner sets `OPENCLAW_STATE_DIR` and `OPENCLAW_CONFIG_PATH` for each agent call, overriding inherited paths and Harbor overrides and scrubbing inherited `OPENCLAW_HOME` and `OPENCLAW_CONFIG` (unless explicitly provided in the call environment) so retries use the same trial files.

When generating the trial `openclaw.json`, the runner sets `sandbox` to `{"mode": "off"}` in `agents.defaults` and overrides any `sandbox` field on the selected `agents.list` entry (matched case-insensitively by `OPENCLAW_AGENT_ID`, falling back to `"default": true` when using `"main"` without an explicit `"main"` entry) without modifying other entries or host `~/.openclaw/openclaw.json`.

### Auto-skill

Skill hints are loaded per-task (highest priority first):

1. **`dataset/<task>/skill.md`** — a manual override file. If it exists, its content is injected verbatim (truncated to 3000 chars). Always active.
2. **`dataset/<task>/solution/solve.sh`** — auto-parsed into a step-by-step hint. **Disabled by default**; enable with `SKILL_FROM_SOLUTION=1`.

The dataset directory is resolved via the `DATASET_DIR` env var (default `dataset`, relative to the `harbor run` working directory).

Harbor `--agent-env` values for `DATASET_DIR` and `SKILL_FROM_SOLUTION` take precedence over host settings for that trial. Use `--agent-env SKILL_FROM_SOLUTION=0` to disable solution hints even if the host enables them. Manual hints still take priority. If the runner finds a manual `skill.md` but it is blank or cannot be read, the trial proceeds without a hint, even when solution hints are enabled.

When `SKILL_FROM_SOLUTION=1`, auto-parsing removes unquoted trailing shell comments while preserving `#` inside quoted or escaped command text.
In single-line Bash arithmetic expressions such as `size=$((1 << bits))`
and `(( size = 1 << bits ))`, the hint keeps the shift and lists subsequent
commands as separate steps. A heredoc can still follow the expression.
Heredocs end only on an exact delimiter line. With `<<-`, the parser strips
leading tabs from the body and delimiter line but preserves spaces.
For a simple overwrite (`cat > file` or `tee file`), the generated Approach
step can use a short write hint. For appends (`cat >> file`, `tee -a file`)
and transformations (`sort -u > file`), the step keeps the receiving command
so the reader can see how it uses the heredoc input.

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `OPENCLAW_VERSION` | `2026.4.14` | Version string reported by `version()`. |
| `OPENCLAW_AGENT_ID` | `main` | OpenClaw agent-id passed via `--agent`. |
| `OPENCLAW_TIMEOUT` | `600` | Per-call timeout (s) passed as `--timeout` to OpenClaw. Also the floor for the subprocess total-timeout guard. |
| `OPENCLAW_NO_OUTPUT_TIMEOUT` | `500` | Kill the OpenClaw subprocess after this many seconds with zero stdout (API-hang guard). |
| `OPENCLAW_THINKING` | `off` | OpenClaw thinking mode (`off` / `low` / `high`). |
| `OPENCLAW_MAX_ITERATIONS` | `0` | Max agent-loop iterations (0 = unlimited). |
| `OPENCLAW_MAX_STDOUT_BYTES` | `102400` | Kill OpenClaw subprocess if stdout exceeds this (infinite-generation guard). |
| `DOCKER_EXEC_TIMEOUT` | `600` | Per-command `environment.exec()` timeout in seconds. |
| `DOCKER_INSPECT_TIMEOUT` | `30` | Per-call timeout (s) for host `docker ps` and `docker inspect` subprocesses during `setup()`. |
| `DATASET_DIR` | `dataset` | Path to the task dataset directory (used to locate `skill.md` / `solution/solve.sh`). |
| `SKILL_FROM_SOLUTION` | `0` | Set to `1` to enable auto-generated skill hints from `solution/solve.sh`. |

Harbor `--agent-env` overrides the host values of `OPENCLAW_AGENT_ID` and `OPENCLAW_THINKING`. Agent IDs are case-insensitive, start with a letter or digit and accept up to 64 ASCII letters, digits, underscores or hyphens.

For numeric limits, a valid Harbor `--agent-env` value takes precedence over the host environment for that trial only. Invalid overrides fall back to the host setting.

---

## License

Apache License 2.0, matching harbor's license.

---

## Acknowledgements

- [harbor](https://github.com/harbor-framework/harbor) — agent evaluation framework
- [terminal-bench](https://github.com/laude-institute/terminal-bench) — task dataset format
- [OpenClaw](https://github.com/openclaw/openclaw) — host-side agent CLI
