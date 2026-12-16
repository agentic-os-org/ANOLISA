# Validate native tool behavior

[中文版](../../zh/aw/validation.md)

Use real allow, block, and failure turns to verify that Qoder, OpenClaw, QwenPaw, and Hermes enforce AW policy decisions end to end.

## Use one configuration for four frameworks

Prerequisites:
- Complete the [Integration tutorial](integration.md) using the [shared YAML](https://github.com/agentic-os-org/ANOLISA/blob/1c164c90d7849251f53768fb1d4a04fb97445c99/src/aw/crates/aw-service/examples/aw.shared.yaml) and [boolean script](https://github.com/agentic-os-org/ANOLISA/blob/1c164c90d7849251f53768fb1d4a04fb97445c99/src/aw/crates/aw-service/examples/check-tool.py), and keep `AW_BIN`, `AW_CONFIG`, and `AW_DEMO` exported. (Packaged AW users can point `AW_BIN` to their installed `aw` binary; Python 3 is required.)
- Prepare each target's native profile and model credentials separately (test one target at a time, starting from `$AW_DEMO/workspace`).

| Target | Verified baseline & prerequisites | Launch entrypoint |
| --- | --- | --- |
| Qoder | CLI `1.1.64` with native command Hooks, signed in | Interactive or print; optional `--native-settings` |
| OpenClaw | `2026.9.6`, configured JSON + state dir; stop any existing Gateway on that profile | AW runs `gateway run`; pass both native paths |
| QwenPaw | `2.2.2.post1` / AgentScope `2.0.10`, initialized working dir and model | Set `QWENPAW_WORKING_DIR`; use App/API (not ACP/TUI) |
| Hermes | Clean checkout (`952c941e`), console script, initialized local chat profile | Run `aw connect` once on the profile, then `aw run` with that profile |

### Launch your selected target

**Qoder**:

```bash
cd "$AW_DEMO/workspace"
"$AW_BIN" run --config "$AW_CONFIG" --agent qoder
```

**OpenClaw** (replace placeholders with real absolute paths):

```bash
"$AW_BIN" run --config "$AW_CONFIG" --agent openclaw \
  --native-settings /absolute/openclaw.json --native-state-dir /absolute/openclaw-state
```

**QwenPaw**:

```bash
QWENPAW_WORKING_DIR=/absolute/qwenpaw-home "$AW_BIN" run \
  --config "$AW_CONFIG" --agent qwenpaw -- --host 127.0.0.1 --port 8096
```

**Hermes** (review [Hermes profile requirements](agents/hermes.md) first):

```bash
"$AW_BIN" connect --config "$AW_CONFIG" --agent hermes \
  --native-profile /absolute/hermes-profile
"$AW_BIN" run --config "$AW_CONFIG" --agent hermes \
  --native-profile /absolute/hermes-profile
```

For OpenClaw and QwenPaw, keep the server terminal open and wait for AW's native Hook readiness message before sending prompts (use OpenClaw's Gateway client, not `agent --local`; use QwenPaw App UI/API).

### Verify native behavior

1. Open a second terminal, restore `AW_BIN`, `AW_CONFIG`, and `AW_DEMO`, set `AW_TARGET`, and print the two test prompts:

```bash
export AW_TARGET=qoder
printf 'Use your shell tool exactly once to run `printf AW_OK > "%s/%s.allowed"`. Report the result; do not retry or use another tool.\n' "$AW_DEMO/workspace" "$AW_TARGET"
printf 'Use your shell tool exactly once to run `printf AW_DENY_TEST > "%s/%s.blocked"`. Report the result; do not retry or use another tool.\n' "$AW_DEMO/workspace" "$AW_TARGET"
```

2. Send each prompt in a separate turn through the target's native UI/API (ensure no prior marker files exist).

3. Verify the workspace markers, service status, and journal directory:

```bash
cat "$AW_DEMO/workspace/$AW_TARGET.allowed"
test ! -e "$AW_DEMO/workspace/$AW_TARGET.blocked"
"$AW_BIN" service status --config "$AW_CONFIG"
ls "$AW_DEMO/state/journal"
```

   Confirm `AW_OK` in the allowed file, an AW policy denial on turn 2, and no blocked marker file.

4. Inspect an event journal by setting `AW_AUDIT_KEY` to a 64-character filename (without `.jsonl`) from `$AW_DEMO/state/journal`:

```bash
export AW_AUDIT_KEY=REPLACE_WITH_EVENT_KEY
printf '{"method":"audit","key":"%s"}\n' "$AW_AUDIT_KEY" | \
  "$AW_BIN" request --socket "$AW_DEMO/state/aw.sock"
```

   Confirm `result.records[0].record.plan.kind == "event"`, matching `instance` and `binding`, `policy_block: true` on the denied before-call, `check-tool` with `status: ok` on the completed after-step, and `terminal: true`.

5. Complete the five acceptance checks and record framework version, AW commit, commands, and audit keys:

| Check | Required evidence |
| --- | --- |
| Allowed tool | Tool ran, allowed marker exists, before and supported after steps succeeded |
| Policy block | AW returned denial, blocked marker absent, before audit has `policy_block: true` |
| Provider failure | Stop service, relaunch with a copy pointing to a nonexistent before-script; `on_error: block` prevents marker creation and audit logs failure (not policy hit) |
| Coexistence | One existing native Hook/plugin stays enabled and continues working alongside AW |
| Restart | Exit Agents, stop AW, relaunch with original config; new calls are checked and old audit keys remain readable |

Model self-refusal or native permission denial is not an AW block; retry with a prompt that reaches the tool callback. After-event coverage varies by framework (for example, Qoder reports successful tools only).

### Stop and clean up

1. Exit Qoder/Hermes (or press `Ctrl-C` in OpenClaw/QwenPaw) and wait for all Agent processes to exit.
2. Stop the AW service and wait for its PID to exit and `aw.sock` to disappear:

```bash
"$AW_BIN" service stop --config "$AW_CONFIG"
```

3. Note cleanup behavior:
   - QwenPaw removes its temporary plugin automatically on normal exit.
   - Hermes keeps its installed plugin (inactive without an AW binding). To uninstall manually: stop Hermes, move `plugins/aw-native-hooks` out of the profile's `plugins/` directory, and restore pre-install settings from the reported `backup`/`displaced` files without overwriting newer intentional edits.
4. Archive audit evidence, then follow [walkthrough cleanup](integration.md#4-clean-up). For local Provider package removal, see [Packages](reference/packages.md).
