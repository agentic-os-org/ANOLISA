# OpenClaw Troubleshooting

Use this when non-interactive OpenClaw installation or Alibaba Cloud Model Studio configuration fails.

## Quick Checks

If you link `scripts/install-openclaw.sh` into a directory on `PATH` as
`install-openclaw`, run `install-openclaw --help` to verify the link offline.
The wrapper follows each link with plain `readlink`. Keep `install_openclaw.py`
beside the original wrapper. If the wrapper cannot locate itself, check that
the chain reaches a regular file within 40 links.

If the script reports `OpenClaw config busy`, wait until the other installer
finishes before retrying. If it reports `Cannot lock OpenClaw config`, check
directory permissions and local filesystem locking support first. Keep the
existing configuration and backup in place.

If the installer reports `unpaired Unicode surrogate`, check for a truncated
character in the existing JSON or the supplied settings. Correct the value
and retry. If writing the temporary config fails, the installer leaves
`openclaw.json` and any existing `openclaw.json.bak` unchanged.

If the config depends on its own backup path, replacing the backup could break
its symlink chain or overwrite the only recovery copy. For example, avoid pointing
`openclaw.json` at `openclaw.json.bak`. Keep the original file and links intact,
copy the desired settings to a separate private file, and use that file with
`--config`. Check the path with `--dry-run` before installing.

If the installer reports `Cannot write OpenClaw config`, check write permissions
on the config directory and verify `openclaw.json.bak` is not a directory.
If the final config replacement fails, the installer tries to restore the
previous backup. If a warning says `Previous backup kept at`, check that
private copy and the current `.bak` before retrying. Both can contain API keys.
A first backup stays in place when there was no previous copy.

If the installer reports `Cannot safely update OpenClaw config`, the existing
file repeats a key within one object or contains a number that cannot be saved
as standard JSON, such as `NaN` or `1e400`. Both files are left unchanged. Keep
one copy of the repeated key or correct the number, then retry.

For a retry, run the same entry script. It uses `apt-get` on Debian and Ubuntu
or `dnf`/`yum` on RPM-based systems to install missing Node.js and npm packages.
If the repository provides only an older Node.js version, install Node.js 22
or later and npm before you retry. The script checks the version again before
it installs OpenClaw, writes the configuration, and restarts the gateway.

```bash
python3 scripts/install_openclaw.py \
  --billing payg \
  --api-key "$BAILIAN_API_KEY"
```

For a non-root installation, the script uses `sudo --preserve-env` to pass
proxy settings to the package manager and the selected registry to npm.
If sudo rejects the request, ask your administrator to check the policy for
the listed environment variables.

```bash
openclaw --version
openclaw models list
openclaw agent --message "hello" --agent main
openclaw gateway health
openclaw status
openclaw plugins list
openclaw channels status --probe
openclaw logs --follow
```

If an agent shell appears stuck during gateway startup, use `scripts/install_openclaw.py`. It starts OpenClaw through `openclaw gateway install` and `openclaw gateway restart`, waits for the gateway port, then runs an agent message smoke test. Do not run `openclaw gateway --force` as a long-lived foreground command from an agent shell.

If the script stops because the gateway port is used by a non-OpenClaw process, ask the user whether to stop that process or choose another port with `--gateway-port`.

Captured output from helper commands (`ps`, `fuser`, `lsof`, `journalctl`, and `openclaw` status or smoke checks) is decoded as UTF-8 with replacement characters (`U+FFFD`), so non-UTF-8 bytes in process arguments or gateway logs will not abort port cleanup or diagnostics.

When resolving executables across `PATH` and the default system bin directories (`/usr/local/bin`, `/usr/bin`, `/bin`, `/usr/sbin`, `/sbin`), `find_command()` skips unreadable, unsearchable, or invalid entries (such as permission-denied directories, overly long paths, or NUL-containing entries) and continues probing later entries instead of aborting command discovery.

When probing for the optional `tokenless` adapter (`ANOLISA_TOKENLESS_ADAPTER_DIR`, `/usr/share/anolisa/adapters/tokenless`, `~/.local/share/anolisa/adapters/tokenless`, or the source-tree relative `tokenless/adapters/tokenless` path), unreadable or unsearchable candidate paths are skipped cleanly instead of aborting installation. If `openclaw/scripts/install.sh` cannot be inspected (or is missing), the installer prints a diagnostic and returns without a retry command—fix directory permissions or pass `--skip-tokenless`. Only when launching `install.sh` fails does the installer print a shell-quoted `ANOLISA_ADAPTER_DIR=... bash ...` retry command.

If the installer reports `Invalid --config path`, pass a file path rather than an empty or whitespace-only string, a path containing NUL bytes, a trailing directory separator (such as `/tmp/cfgdir/`), or a directory target like `.`, `..`, or `~`. Validation runs before preflight checks, directory creation, locking, or `--dry-run` output.

If the model endpoint returns an HTTP error during pre-flight, check the status code and the hint that follows it. The installer shows up to 500 characters of the provider message. If the response body exceeds 64 KiB or the read fails, the installer omits the message and keeps the status and hint.

For a complete body that cannot be decoded or re-serialized as JSON (for example, malformed JSON, deeply nested payloads, or integers exceeding Python's digit conversion limit), `extract_error_message()` falls back to the first 500 characters of the stripped response text.

Pre-flight also refuses to follow HTTP redirects (3xx) so `x-api-key` is never forwarded to another endpoint or host. If an endpoint responds with a redirect, pass the final endpoint URL via `--base-url`.

If `openclaw agent --message ...` prints `EMBEDDED FALLBACK`, do not count the model smoke test as healthy. Rerun the installer first so it can reset stale read-only local operator device state, then check whether the gateway itself is healthy:

```bash
openclaw gateway health
openclaw status
journalctl --user -u openclaw-gateway.service -n 200 --no-pager
```

If the fallback says `pairing required` or `scope upgrade pending approval`, rerun the installer instead of manually approving devices. The script clears stale read-only local operator pairing state and retries the message smoke test:

```bash
python3 scripts/install_openclaw.py \
  --billing payg \
  --api-key "$BAILIAN_API_KEY"
```

If `identity/` or `devices/` is read-only and the installer warns that it could not update or remove cached device-auth or pairing files, fix directory write permissions before rerunning so stale read-only operator state can be cleared.

Check the config:

```bash
python3 - <<'PY'
import json, os
p = os.path.expanduser('~/.openclaw/openclaw.json')
d = json.load(open(p))
print('primary:', d.get('agents', {}).get('defaults', {}).get('model', {}).get('primary'))
print('gateway:', d.get('gateway', {}))
print('providers:', list(d.get('models', {}).get('providers', {}).keys()))
for k, v in d.get('models', {}).get('providers', {}).items():
    print(k, v.get('api'), v.get('baseUrl'))
print('channels:', d.get('channels', {}).keys())
PY
```

If gateway reports `Unrecognized key: "aliyunModelStudio"`, remove that root key from `~/.openclaw/openclaw.json`. It is not accepted by the OpenClaw schema.

## API Key or 401

Symptoms:

- `No API key found for provider ...`
- `HTTP 401: Incorrect API key provided`
- gateway starts but model calls fail

Likely causes:

- API key is empty, expired, copied with whitespace, or from a different billing plan.
- Base URL does not match the billing plan.
- OpenClaw has stale cached model config under `~/.openclaw/agents/main/agent/models.json`.

Fix:

```bash
python3 scripts/install_openclaw.py \
  --billing coding \
  --api-key "$CODING_PLAN_API_KEY" \
```

If stale cache is suspected, delete only the cached provider section or move the file aside, then restart OpenClaw:

```bash
mv ~/.openclaw/agents/main/agent/models.json ~/.openclaw/agents/main/agent/models.json.bak
openclaw gateway restart
```

## Billing/Base URL Mismatch

Expected OpenClaw provider config:

| Billing | Provider ID | Base URL |
|---|---|---|
| Pay-as-you-go | `bailian` | `https://dashscope.aliyuncs.com/apps/anthropic` |
| Pay-as-you-go Singapore | `bailian` | `https://dashscope-intl.aliyuncs.com/apps/anthropic` |
| Coding Plan | `bailian-coding-plan` | `https://coding.dashscope.aliyuncs.com/apps/anthropic` |
| Token Plan | `bailian-token-plan` | `https://token-plan.cn-beijing.maas.aliyuncs.com/apps/anthropic` |

Do not mix `/compatible-mode/v1` endpoints into OpenClaw's Alibaba Cloud Model Studio Anthropic config. Those endpoints are for OpenAI-compatible clients, not the documented OpenClaw provider shape.

- The compatibility wrapper `install-openclaw.sh --provider` maps `bailian-coding-plan` and `bailian-token-plan` to the Coding/Token billing modes, so the provider ID and Base URL above stay paired. A custom ID is forwarded as `--provider-id` and keeps the pay-as-you-go Base URL.

## Wrong Default Model

Symptoms:

- `agents.defaults.model.primary` points to `qwen/...`, `modelstudio/...`, or another old provider.
- `openclaw models list` does not show the intended `bailian-*` provider.

Fix by re-running the script with the intended billing mode and model:

```bash
python3 scripts/install_openclaw.py \
  --billing token \
  --api-key "$BAILIAN_TOKEN_PLAN_API_KEY" \
  --model-id qwen3.6-plus
```

## Gateway Auth

For local single-machine setup, the script defaults to:

```json
{
  "gateway": {
    "mode": "local",
    "bind": "loopback",
    "auth": { "mode": "none" }
  }
}
```

For remote/shared access, do not leave auth disabled. Re-run with:

```bash
python3 scripts/install_openclaw.py \
  --gateway-auth-mode keep \
  --doctor-fix \
  --api-key "$BAILIAN_API_KEY"
```

## DingTalk Plugin Issues

Default plugin:

```bash
openclaw plugins install @soimy/dingtalk
```

Verify:

```bash
openclaw plugins list
openclaw channels status --probe
```

If schema validation says `must NOT have additional properties`, remove unsupported fields from `channels.dingtalk` and rerun the installer.

If the installer exits with `Invalid OpenClaw config in ...: "plugins" must be a JSON object` or `"plugins.allow" must be a JSON array of plugin names`, the existing `openclaw.json` carries a malformed plugin section (for example `"plugins": null` or `"allow": "dingtalk"`). Nothing is written or backed up in that case. Edit the file so `plugins` is an object and `plugins.allow` is an array of plugin name strings, then rerun the installer.

## Existing Skill Directories Are Malformed

If the installer exits with `Invalid OpenClaw config in ...: "skills.load.extraDirs[N]" must be a path string` or `"skills.load.extraDirs" must be a JSON array of paths`, the existing `openclaw.json` has a skill directory list that `--skills-extra-dir` cannot extend without losing entries. Nothing is written or backed up in that case. `N` counts from 0. Show the list to the user, confirm which directories to keep, and change it to an array of path strings such as `["/opt/skills"]`. Then rerun the installer with the same `--skills-extra-dir`.

## Device Identity Required

If the dashboard/browser reports `device identity required`, reset pending devices before opening the dashboard again:

```bash
openclaw devices clear --pending --yes
openclaw dashboard --no-open
```

If needed:

```bash
openclaw devices clear --pending --yes
openclaw dashboard --no-open
```
