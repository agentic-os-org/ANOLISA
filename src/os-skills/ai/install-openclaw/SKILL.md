---
name: install-openclaw
description: Install and configure OpenClaw non-interactively with Alibaba Cloud Model Studio. Use when the user asks to install OpenClaw, configure Aliyun Bailian/Model Studio/DashScope credentials, choose pay-as-you-go, Coding Plan, or Token Plan billing, set Base URL/model config, optionally configure DingTalk, start the local gateway service, or troubleshoot OpenClaw model/auth/channel setup.
---

# OpenClaw Non-Interactive Setup

Use this skill to turn a user's one-sentence request into a complete local OpenClaw setup. The normal path is one script command: resolve the Alibaba Cloud Model Studio plan, validate the API key/Base URL/model combination with the official `anthropic-messages` endpoint shape, install Node.js/npm/OpenClaw when needed, write config, install/restart the local gateway service, and verify a real local `openclaw agent` message through Gateway.

Do not execute `openclaw onboard` unless the user explicitly asks for interactive setup or asks to skip first-run BOOTSTRAP onboarding. After setup, always tell the user they can run `openclaw onboard --skip-bootstrap` if they want the first real task to run without the introductory BOOTSTRAP flow. Do not configure DingTalk unless the user provides DingTalk credentials or asks for DingTalk access.

## 运行参数范围

网关端口 `--gateway-port` 必须为 1..65535 的整数；command、ready、status、
write-check 四个网关超时及 `--preflight-timeout` 必须为正整数秒数。
非法值会在依赖检查、写配置或模型调用之前拒绝，含 precheck-only/skip 模式。
默认值仍为端口 18789，五项超时分别为 30、30、8、60、20 秒。
跳过模型检查应使用 `--skip-preflight`，不应使用零超时。

## Billing

Map user wording to `--billing`:

| User says | Use |
|---|---|
| 按量付费, 后付费, DashScope, 百炼 API Key | `payg` |
| Coding Plan, 订阅 coding, Coding Plan 专属 API Key | `coding` |
| Token Plan, 团队版, token 订阅 | `token` |

Do not infer Coding Plan or Token Plan only from a raw API key string. A normal
Alibaba Cloud Model Studio/DashScope/百炼 API Key is pay-as-you-go unless the
user explicitly says Coding Plan or Token Plan.

Default to `--billing payg --region china` when the user does not specify billing or region. If the user gives no API key and no usable environment variable, ask for the key and include the matching source URL:

- Pay-as-you-go: https://help.aliyun.com/zh/model-studio/get-api-key
- Coding Plan: https://bailian.console.aliyun.com/cn-beijing/?tab=model#/efm/coding_plan
- Token Plan: https://bailian.console.aliyun.com/?tab=plan#/efm/subscription/overview

Use `--region singapore` only for pay-as-you-go Singapore. If the user gives a custom Alibaba Cloud compatible endpoint, pass it through with `--base-url`; otherwise use the billing-specific defaults from the official OpenClaw guide. For deeper billing details, read `references/aliyun-model-studio-openclaw.md`.

## Execute

If the user asks to install OpenClaw but has not provided an API key, run the
basic dependency precheck first:

```bash
python3 /home/ecs-user/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --billing payg \
  --precheck-only
```

After precheck passes, tell the user the matching API key source URL printed by
the script. If the user already provided an API key, run the full install
directly; the script performs the same dependency precheck before installing.

Run exactly this script from the installed skill directory for full install:

```bash
python3 /home/ecs-user/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --billing payg \
  --api-key "$BAILIAN_API_KEY"
```

If this skill is installed under a different agent home, keep the same relative script path:

```bash
python3 <install-openclaw-skill-dir>/scripts/install_openclaw.py ...
```

The authoritative implementation is `scripts/install_openclaw.py`.
The normal parameters are `--billing`, `--api-key`, `--api-key-env`, `--region`,
`--base-url`, `--model-id`, `--npm-registry`, `--dry-run`, `--precheck-only`,
`--skip-preflight`, `--skip-tokenless`, and DingTalk-specific flags.

## Examples

Pay-as-you-go:

```bash
python3 /home/ecs-user/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --billing payg \
  --api-key "$BAILIAN_API_KEY"
```

Coding Plan:

```bash
python3 /home/ecs-user/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --billing coding \
  --api-key "$CODING_PLAN_API_KEY"
```

Token Plan:

```bash
python3 /home/ecs-user/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --billing token \
  --api-key "$BAILIAN_TOKEN_PLAN_API_KEY"
```

Prefer `--api-key-env NAME` when an environment variable already contains the key:

```bash
python3 /home/ecs-user/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --billing payg \
  --api-key-env BAILIAN_API_KEY
```

Custom endpoint:

```bash
python3 /home/ecs-user/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --billing payg \
  --api-key-env BAILIAN_API_KEY \
  --base-url "https://dashscope.aliyuncs.com/apps/anthropic"
```

With DingTalk:

```bash
python3 /home/ecs-user/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --billing coding \
  --api-key-env CODING_PLAN_API_KEY \
  --dingtalk-client-id "dingxxxxxx" \
  --dingtalk-client-secret "$DINGTALK_CLIENT_SECRET" \
  --install-dingtalk-plugin
```

## What The Script Does

- Checks for Node.js 22 or later and npm. Treats npm as ready only when `npm --version` exits successfully and prints a version to stdout; a broken npm fails precheck with `--no-install-node` and is repaired through the package manager otherwise. Installs missing dependencies with `dnf`, `yum`, or `apt-get`. On Debian and Ubuntu, it requests only `npm` if Node.js already meets the version requirement.
- Runs dependency precheck before installing or writing config. Configuration-only runs skip local command and installation privilege checks.
- Rejects a `HOME` that resolves to `/` (including repeated-slash and `..` forms) before expanding config paths or running dependency precheck, so default paths such as `~/.openclaw/openclaw.json` never land at the filesystem root.
- Runs a model endpoint pre-flight check before writing config or starting Gateway. It uses the official Alibaba Cloud OpenClaw `anthropic-messages` shape and validates the resolved API key, Base URL, and model ID. Pass `--skip-preflight` only when the endpoint is temporarily unreachable and the user accepts deferring validation to Gateway startup.
- Treats a complete HTTP 200 JSON response with a top-level `type=error` or explicit `error` object/string as a failed model pre-flight, includes the provider message, and never parses a locally truncated response as a confirmed error.
- With `--dry-run`, still resolves config and runs the model pre-flight check, but skips local install/config/gateway changes. Combine with `--skip-preflight` only for an offline local-flow preview.
- With `--precheck-only`, checks only local dependencies and prints the API key source; it does not require or validate an API key.
- Reuses an existing OpenClaw CLI or installs it with npm. After Node setup or npm installation, `openclaw --version` must exit successfully and print nonblank stdout before plugin setup or configuration writes. Use `--force-install-openclaw` to replace a broken launcher. If verification still fails, check which executable PATH selects.
- With `--skip-install-openclaw`, Gateway startup and `--install-dingtalk-plugin` require a working CLI. The installer stops before model pre-flight or configuration changes unless `openclaw --version` exits successfully and prints nonblank output to stdout. Configuration-only runs (`--skip-gateway` without `--install-dingtalk-plugin`) and `--dry-run` previews do not require the CLI.
- Uses npm registry `https://registry.npmmirror.com` by default; override with `--npm-registry`.
- Writes only OpenClaw schema-supported config fields.
- Rejects non-regular config paths (FIFO, directory, device) and unfollowable intermediate `.`/`..` segments (through a missing, non-directory, or unsearchable component) with an explicit error before directory creation or `--dry-run` preview instead of blocking on read or collapsing the path.
- Preserves a valid dotfile symlink at `--config` by locking, staging, and atomically replacing its resolved target (mode `0600`) while keeping `OPENCLAW_CONFIG_PATH` set to the symlink spelling; dangling or broken symlinks are replaced atomically without creating missing targets, and symlinks pointing into unsearchable directories fail closed.
- Uses short, random temporary names in each destination directory. First-time creation needs no extra space in the `--config` filename for staging.
  On updates, the installer saves the original bytes as `<filename>.bak` beside the selected path, even when that path is a symlink.
  If a valid config symlink depends on that backup entry, the installer rejects the path, including during `--dry-run`. Choose a `--config` path that does not go through its own backup.
  On a filesystem with a 255-byte filename limit, allow up to 251 bytes for the config filename and four for `.bak`.
  If the backup name is too long, the installer leaves the config unchanged. Rename the existing file to a shorter name and retry with its new `--config` path.
- Validates `--context-window` and `--max-tokens` as positive integers and requires `--max-tokens <= --context-window` for custom models not in the built-in catalog; built-in models always keep their catalog defaults.
- If a rerun drops a provider model still selected for chat, a tool, a subagent, a heartbeat, or another background task (under `agents.defaults`, `agents.entries`, or `agents.list`), the installer warns and keeps the reference. To keep the model available, rerun with `--extra-model <model-id>`.
- Serializes config merges between local installer processes. If the script reports `OpenClaw config busy`, wait for the other installer to finish before retrying the same command. The busy attempt leaves the config and its backup untouched.
- If the existing `--config` file is not valid UTF-8 (raw undecodable bytes or UTF-16), the installer stops with `Cannot decode <path> as UTF-8: <reason>. Fix the file, then rerun the installer.` and leaves the file and its backup untouched; malformed UTF-8 JSON is still reported as `Invalid JSON in <path>: <reason>`.
- Writes Alibaba Cloud Model Studio config with `api = anthropic-messages`; an empty, whitespace-only, or internal-whitespace/control-character `--provider-api` value is rejected before any config is written instead of silently disabling the model pre-flight check.
- `--dingtalk-dm-policy`, `--dingtalk-group-policy` and `--dingtalk-message-type` are written to `channels.dingtalk` only after trimming and rejecting empty, whitespace-only, internal-whitespace or control-character values, so an unset policy cannot silently disable the channel's routing. `--dingtalk-client-id`, `--dingtalk-client-secret` and `--dingtalk-robot-code` reject internal whitespace the same way.
- The wrapper prints `missing value for --apikey` or `missing value for --provider` when that option is last or empty, instead of a bash parameter-expansion diagnostic.
- The wrapper forwards `--apikey` and `--provider` values that begin with `-` in the attached `--api-key=...`/`--provider-id=...` form, so values such as `-custom`, `--`, or `-h` reach the installer instead of being parsed as options and failing with `expected one argument`.
- The wrapper's `--provider` aliases are trimmed of ASCII and Unicode whitespace together (the Unicode list matches Python `str.isspace()`, including U+001C-U+001F and excluding U+180E), so padding mixed across both, e.g. U+00A0 followed by a space, still maps to its plan in any locale (`LC_ALL=C` included) instead of falling through to `--provider-id`; a whitespace-only value fails with `missing value for --provider`. Padding made of C0/C1 control whitespace (tab, newline, CR, U+001C-U+001F, U+0085) is rejected as a control character when the value is otherwise non-empty.
- The wrapper rejects `--provider` values containing C0 controls (U+0001-U+001F), DEL (U+007F), C1 controls (U+0080-U+009F), raw single-byte 0x80-0x9F, or other invalid UTF-8 in both separate and `--flag=value` forms, and rejects `--apikey` values with such control characters after trimming leading and trailing whitespace (leading/trailing whitespace is still forwarded unchanged). Valid multibyte UTF-8 such as U+00A0/U+3000 padding or non-ASCII provider ids is still accepted, including on Bash 3.2.
- `install_openclaw.py` rejects C1 controls (U+0080-U+009F) and raw bytes decoded through `surrogateescape` in `--provider-id`, `--model-id`, and `--extra-model` values (including padding, checked before trimming), and embedded C1 controls or raw bytes in `--api-key`/`--api-key-env` and `--base-url` values after trimming leading and trailing whitespace, in addition to C0/DEL and whitespace.
- Hardens its own output against non-UTF-8 terminal encodings (`PYTHONIOENCODING=ascii`, or `LC_ALL=C` without `PYTHONUTF8`): progress output and the resolved config path degrade to backslash escapes instead of an uncaught `UnicodeEncodeError` after the config was already written.
- Exits 1 with `error: cannot write installer output: ...` on stderr when stdout writes fail (for example a closed pipe), instead of a `BrokenPipeError` traceback or exit status 120.
- Sets `gateway.mode = local`, `gateway.bind = loopback`, and `gateway.auth.mode = none` for local single-machine setup.
- Starts OpenClaw through `openclaw gateway install` and `openclaw gateway restart` unless `--skip-gateway` is passed.
- Sets `OPENCLAW_CONFIG_PATH` to the absolute path selected by `--config` (default `~/.openclaw/openclaw.json`), sets `OPENCLAW_STATE_DIR` to its parent directory (keeping the symlink spelling when `--config` is a symlink), and clears inherited `OPENCLAW_HOME` for each `openclaw` child process, tokenless plugin install (including the manual tokenless retry command), and printed summary checks whenever the state directory differs from default or `OPENCLAW_STATE_DIR`/`OPENCLAW_HOME` is inherited. This overrides inherited values and leaves the caller's environment unchanged.
  - Before writing the config, the installer uses this path for `openclaw --version` during dependency precheck, when reusing an existing CLI, and after npm installation. Configuration-only runs (`--skip-install-openclaw --skip-gateway` without `--install-dingtalk-plugin`) skip these CLI version probes.
  - Plugin installs, `doctor --fix`, Gateway commands, and the `agent` write-scope smoke test use the same path.
- After the Gateway port is listening, runs a bounded local message smoke test to verify the local operator device has `operator.write`. If stale read-only or unreadable/unserializable local operator device or pairing state exists (including malformed UTF-8, non-finite or precision-losing JSON numbers, duplicate keys, lone surrogates, oversized JSON integers, or deeply nested JSON), the script backs up or skips the broken cache cleanly and retries the message smoke test.
- If the gateway port is occupied by OpenClaw, it clears that stale listener. If the port is occupied by another process, it stops and prints the process details for the user to decide. Process inspection queries untruncated command lines with `ps -ww` (falling back to `ps -p` on strict POSIX `ps`) so long Node/OpenClaw paths are not clipped under narrow `COLUMNS` or piped output. Gateway port/process inspection (`fuser`, `lsof`, `ps`) and fallback log-tail diagnostics degrade cleanly on non-ENOENT `OSError` failures such as permission or exec errors.
- Pins `OPENCLAW_GATEWAY_PORT` to `--gateway-port` and removes any inherited `OPENCLAW_GATEWAY_URL` for `doctor --fix`, `gateway stop`/`install`/`restart`, `gateway status --deep`, and the `agent` write-scope smoke test without mutating the caller's environment.
- **Auto-installs the tokenless OpenClaw plugin** after OpenClaw is installed, for token usage tracking and response compression. Pass `--skip-tokenless` to opt out.
- Prints first-run BOOTSTRAP guidance by default. Tell the user `openclaw onboard --skip-bootstrap` keeps the first real task from being interrupted by OpenClaw's introductory `BOOTSTRAP.md` flow, and that they can still adjust `IDENTITY.md`, `USER.md`, and `SOUL.md` later under the OpenClaw workspace.

## Verify

The script prints useful checks. For the default config without inherited `OPENCLAW_CONFIG_PATH`, `OPENCLAW_STATE_DIR`, or `OPENCLAW_HOME` overrides, prefer:

```bash
openclaw models list
openclaw agent --message "hello" --agent main
openclaw gateway health
openclaw status
```

If you passed `--config` or your shell already sets `OPENCLAW_CONFIG_PATH`, `OPENCLAW_STATE_DIR`, or `OPENCLAW_HOME`, copy the checks printed by the installer so they clear `OPENCLAW_HOME` and target the same state directory, for example:

```bash
env -u OPENCLAW_HOME OPENCLAW_CONFIG_PATH="/path/to/profile/openclaw.json" OPENCLAW_STATE_DIR="/path/to/profile" openclaw models list
```

To repeat the version probe manually, clear `OPENCLAW_HOME` and pass the same absolute config and state directory paths, for example `env -u OPENCLAW_HOME OPENCLAW_CONFIG_PATH="$HOME/.openclaw/openclaw.json" OPENCLAW_STATE_DIR="$HOME/.openclaw" openclaw --version` for the default config.

The script already runs the message smoke test unless `--skip-gateway-write-check` is passed. Do not treat `EMBEDDED FALLBACK` as success, even when terminal styles or line breaks split the phrase; if it mentions `pairing required`, `scope upgrade pending approval`, or `missing scope: operator.write`, read `references/troubleshooting.md`.

## References

- Standard Alibaba Cloud OpenClaw guide: https://help.aliyun.com/zh/model-studio/openclaw
- Read `references/aliyun-model-studio-openclaw.md` for the billing matrix and API key source URLs.
- Read `references/dingtalk-setup-guide.md` only when configuring DingTalk.
- Read `references/troubleshooting.md` when model/auth/channel checks fail.
