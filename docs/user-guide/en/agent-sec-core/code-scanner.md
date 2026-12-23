# Code Scanner Hook Configuration

Code Scanner hooks inspect shell or code tool calls before execution and reuse each Agent host's existing hook interaction model. Environment variables select existing behavior; they do not add approval or blocking responses that the host plugin did not already use.

## Installation

```bash
# Recommended (system mode required)
sudo anolisa --install-mode system install sec-core

# Alternative for Alinux systems with the YUM repository configured
sudo yum install agent-sec-core

# Source build for developers
cd src/agent-sec-core
make build-cli
```

Install or deploy the adapter for the Agent you use as described in the [AgentSecCore quick start](index.md).

## V2 CLI Interface

In the V2 RPM, `agent-sec-cli scan-code` is a Rust client for an already-running
`agent-sec-daemon`. The deployment supplies the daemon endpoint through
`AGENT_SEC_DAEMON_SOCKET`; an absolute `--socket` value overrides that
variable. The CLI never starts a daemon and does not fall back to the V1 Python
implementation.

```bash
export AGENT_SEC_DAEMON_SOCKET=/run/agent-sec-core/daemon.sock

# Scan Bash (default language) or Python source.
agent-sec-cli scan-code --code 'rm -rf /tmp/test'
agent-sec-cli --socket /run/agent-sec-core/daemon.sock \
  scan-code --code 'import os; os.system("rm -rf /")' --language python
```

The default V2 engine uses embedded regex rules. `--mode llm` sends the scan to
the daemon's local Ollama-compatible model service. `--mode` accepts only
`regex` or `llm`; any other value is rejected locally with a usage error before
the daemon is contacted. V2 does not yet accept `--trace-context` or write
code-scan telemetry, so Agent hooks that depend on those features remain
deferred until their migration is complete.

For Bash input, `regex` checks the whole command and each recognized inline
interpreter payload in source order. Quoted examples and comments do not
start a Python scan. A command substitution inside double quotes can:
`echo "$(python3 -c 'print(1)')"` reports `language=python`, while
`echo "python3 -c 'print(1)'"` reports `language=bash`. The scanner reads
these strings as source; it does not run them.

### Source input channels

`scan-code` accepts exactly one source. `--code` carries the snippet as a
command-line argument and behaves as it did in V1; because a single argument is
capped at `MAX_ARG_STRLEN` (128 KiB on Linux), use a file or stdin for larger
sources:

```bash
# Read the source from a UTF-8 file. The CLI resolves the path locally and
# never sends it to the daemon.
agent-sec-cli scan-code --code-file ./large.py --language python

# Read the source from stdin to EOF; --code-stdin is an accepted alias.
cat ./large.py | agent-sec-cli scan-code --stdin --language python
```

`--code`, `--code-file`, and `--stdin` are mutually exclusive. Combining a
non-empty `--code` with `--code-file` or `--stdin`, or combining `--code-file`
with `--stdin`, fails before any daemon traffic. An omitted or empty `--code`
counts as absent, so `--code "" --code-file <path>` reads the file. The resolved
source is still sent in `CodeScanParams.code`, so the daemon request contract is
unchanged.

File and stdin input must be valid UTF-8. The daemon's 4 MiB business frame
(4194304 bytes) bounds the encoded request, not the raw source: JSON escaping
and the request envelope add overhead, so a source below 4 MiB can still be
undeliverable once serialized. The CLI measures the request the same way the
transport does and rejects it locally, before connecting, with a nonzero exit:

| Condition | Message |
|---|---|
| No source on any channel | `Error: a code source is required (use --code '<source>', --code-file <path>, or --stdin)` |
| More than one source channel | `Error: --code cannot be combined with --code-file or --stdin` |
| Unreadable file or stdin | `agent-sec-cli: cannot read scan-code input: <reason>` |
| Non-UTF-8 input | `agent-sec-cli: scan-code input must be valid UTF-8` |
| Encoded request over the 4 MiB business frame | `agent-sec-cli: scan-code input exceeds the 4 MiB business frame limit` |

## LLM Mode

The daemon reads `AGENT_SEC_OLLAMA_MODEL` (default `warden`) and the shared
`AGENT_SEC_MODEL_SERVICE_BACKEND`, `AGENT_SEC_MODEL_SERVICE_BASE_URL`, and
`AGENT_SEC_MODEL_SERVICE_TIMEOUT` settings. The base URL must resolve to a
loopback host. The per-request timeout accepts 1–300 seconds; the daemon
reserves `3 * timeout + 1` seconds for model availability, chat, and one retry.
The CLI waits for the maximum legal daemon budget by default, while an explicit
`--timeout-ms` can intentionally shorten the client deadline.

A missing model, inference failure, or unparsable output returns a parseable
`error` result and nonzero CLI exit. A 200 response whose parsed JSON body is not
a chat reply (an array, a scalar, or an object without `message.content`) is also
an `error` result, and its summary names the body shape, for example
`non-object chat response body: array`. A model `DENY` verdict returns a
successful `warn` result with the `llm-judge` finding.

When the model reply is free text instead of JSON, the fallback only accepts
`PASS` or `DENY` as standalone ASCII words, where a word character is
`[A-Za-z0-9_]`. A reply that only embeds the token inside an underscore-joined
fragment such as `PASS_` or `DENY_FLAG` is unparsable and returns the `error`
result with a nonzero CLI exit. CJK text adjacent to the token is
boundary-neutral and matches the Python CLI, so `PASS中文` still reads as
`PASS`. The `error` result reports that the scanner could not decide; Agent
hooks may still allow scanner failures, so it does not guarantee that every
hook blocks execution.

## Environment Variables

| Agent plugin | `CODE_SCANNER_HOOK_ENABLED` | `CODE_SCANNER_MODE` | `CODE_SCANNER_TIMEOUT` |
|---|---|---|---|
| Qoder | `true` / `false` | `observe`, `ask`, `block` | Supported; default 10 seconds |
| Qwen Code | `true` / `false` | `observe`, `ask`, `block` | Supported; default 10 seconds |
| Codex | `true` / `false` | `observe`, `block` | Supported; default 10 seconds |
| Cosh | `true` / `false` | `ask` only | Not supported; fixed at 10 seconds |
| Hermes | `true` / `false` | `observe`, `block` | Not supported; uses capability `timeout` |
| OpenClaw | `true` / `false` | `observe`, `ask`, `block` | Not supported; fixed at 10 seconds |

`CODE_SCANNER_HOOK_ENABLED=false` skips hook input processing and CLI invocation. On Hermes and OpenClaw, a valid boolean environment value overrides capability `enabled`; an invalid value is treated as unset and falls back to capability configuration.

`CODE_SCANNER_MODE` controls how a plugin handles scanner `warn` and `deny` verdicts with findings:

- `observe` scans and audits while allowing the tool call.
- `ask` uses the host's existing approval interaction.
- `block` uses the host's existing deny or block interaction.

Compatibility aliases are normalized before host capability checks: `debug` maps to `observe`, and `deny` maps to `block`. `warn`, invalid values, and modes unsupported by that host are treated as unset; these configuration diagnostics never enter stdout, system messages, or other HookOutput. Standalone scripts write bounded diagnostics to stderr, while Hermes/OpenClaw capabilities write them to the host logger.

Consequently, Cosh keeps its fixed `ask` response when given `observe` or `block`; Codex and Hermes ignore `ask`; OpenClaw supports `observe`, `ask`, and `block`, with `deny` normalized to `block`. Unsupported modes use the same default or native configuration the plugin would use if `CODE_SCANNER_MODE` were absent.

## Native Configuration Precedence

Hermes preserves `[capabilities.code-scan]` configuration:

```toml
[capabilities.code-scan]
enabled = true
timeout = 10
enable_block = false
```

A supported `CODE_SCANNER_MODE` overrides `enable_block`; otherwise `enable_block=true` selects block and `false` selects observe.

OpenClaw preserves `capabilities["scan-code"].enabled` and `codeScanRequireApproval`. A supported `CODE_SCANNER_MODE` overrides `codeScanRequireApproval`; otherwise `true` selects ask and `false` selects observe. In `ask` mode, ordinary findings return `requireApproval`; in `block` mode, ordinary findings return `{ block: true, blockReason }`.

## Examples

```bash
# Qoder or Qwen Code: request approval
CODE_SCANNER_MODE=ask qoder
CODE_SCANNER_MODE=ask qwen

# Codex: block scanner warn and deny findings
CODE_SCANNER_MODE=block codex

# Disable the hook completely
CODE_SCANNER_HOOK_ENABLED=false codex
```

For managed services, set these variables in the startup environment of the service that launches the hook and restart that service. If the Codex TUI connects to a running app-server, see [Codex configuration](index.md#codex).

Do not add `CODE_SCANNER_TIMEOUT` for Cosh, Hermes, or OpenClaw because those adapters do not consume it.

## Failure and Safety Semantics

CLI startup failures, timeouts, nonzero exits, invalid JSON, and unknown verdicts fail open. Invalid or unsupported configuration is equivalent to an unset variable.

Hermes and OpenClaw retain their existing self-protect findings, which force block when a tool call attempts to disable the security plugin. This is a fixed safety exception, not an additional configurable MODE. Disabling the entire hook skips scanning, including self-protect checks.

## Hook MODE vs Scanner Engine

`CODE_SCANNER_MODE` controls the host hook response. It does not select the scanning engine. V2 uses embedded regex rules by default and the daemon-backed local model service when the caller selects `--mode llm`.
