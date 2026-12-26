#!/bin/bash

set -euo pipefail

# shellcheck source=lib-discover.sh
source "$(dirname "$0")/lib-discover.sh"
# shellcheck source=lib-openclaw.sh
source "$(dirname "$0")/lib-openclaw.sh"

OPENCLAW_HOME="${OPENCLAW_HOME:-$HOME/.openclaw}"
OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR:-$OPENCLAW_HOME}"
OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR%/}"
OPENCLAW_HOME="${OPENCLAW_HOME%/}"
OPENCLAW_BIN="${OPENCLAW_BIN:-openclaw}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
SKILL_DST="${OPENCLAW_STATE_DIR%/}/skills/ws-ckpt"
OPENCLAW_CONFIG="${OPENCLAW_CONFIG_PATH:-${OPENCLAW_STATE_DIR}/openclaw.json}"
if [[ "$OPENCLAW_CONFIG" == "~" || "$OPENCLAW_CONFIG" == "~/"* ]]; then
    OPENCLAW_CONFIG="${OPENCLAW_CONFIG/#\~/$HOME}"
fi

# 1. Check OpenClaw compatibility before any mutation. Dry-run should not require the CLI.
if [ "$DRY_RUN" != "1" ]; then
    openclaw_cli_found=0
    if [[ "$OPENCLAW_BIN" != */* ]]; then
        resolved_openclaw_bin="$(PATH="${PATH:+$PATH:}${HOME:+$HOME/.local/bin:}${OPENCLAW_STATE_DIR%/}/bin:/usr/local/bin" command -v "$OPENCLAW_BIN" 2>/dev/null || true)"
        if [ -n "$resolved_openclaw_bin" ]; then
            OPENCLAW_BIN="$resolved_openclaw_bin"
            openclaw_cli_found=1
        fi
    elif command -v "$OPENCLAW_BIN" &>/dev/null; then
        openclaw_cli_found=1
    fi
    if [ "$openclaw_cli_found" != "1" ]; then
        echo "ERROR: openclaw is not installed, please install openclaw first"
        exit 1
    fi
    if ! probe_openclaw_compat "$OPENCLAW_BIN" "$OPENCLAW_STATE_DIR"; then
        echo "ERROR: cannot install ws-ckpt: $OPENCLAW_COMPAT_ERROR" >&2
        exit 1
    fi
fi

# 2. Try plugin install (preferred).
if PLUGIN_SRC=$(find_plugin_src openclaw); then
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: probe '$OPENCLAW_BIN --version' and require OpenClaw >=$OPENCLAW_MIN_VERSION"
        echo "DRY-RUN: probe '$OPENCLAW_BIN plugins install --help' for --accept-capabilities"
        echo "DRY-RUN: read effective tools.allow and tools.alsoAllow via '$OPENCLAW_BIN config get <path> --json'"
        echo "DRY-RUN: write the merged active allowlist via '$OPENCLAW_BIN config set <path> <merged-json>' (conditional on >=$OPENCLAW_CONDITIONAL_CONFIG_VERSION; plain JSON only without \$include on older supported versions)"
        echo "DRY-RUN: env -u OPENCLAW_HOME OPENCLAW_STATE_DIR=$OPENCLAW_STATE_DIR $OPENCLAW_BIN plugins install $PLUGIN_SRC --force [--accept-capabilities when supported]"
        echo "DRY-RUN: env -u OPENCLAW_HOME OPENCLAW_STATE_DIR=$OPENCLAW_STATE_DIR $OPENCLAW_BIN plugins enable ws-ckpt"
        echo "DRY-RUN: require OpenClaw >=$OPENCLAW_CONVERSATION_ACCESS_VERSION for turn-end auto-checkpoints before installing the plugin"
        echo "DRY-RUN: read and set plugins.entries.ws-ckpt.hooks.allowConversationAccess=true via the official config CLI"
        echo "DRY-RUN: verify the selected gateway service uses $OPENCLAW_CONFIG via '$OPENCLAW_BIN gateway status --json --no-probe' before restarting with the same state dir and config; otherwise require a manual restart of the corresponding instance"
        echo "DRY-RUN: skip restart if status confirms no running gateway; saved authorization applies at the next start and offline --local is ready"
        echo "DRY-RUN: gateway restart interrupts active Agent turns; install or update while idle"
        exit 0
    fi

    if ! openclaw_version_ge_release "$OPENCLAW_VERSION" "$OPENCLAW_CONVERSATION_ACCESS_VERSION"; then
        echo "ERROR: turn-end auto-checkpoints are unavailable on OpenClaw $OPENCLAW_VERSION. Upgrade to $OPENCLAW_CONVERSATION_ACCESS_VERSION or later, then reinstall the plugin. No plugin or config changes were made." >&2
        exit 1
    fi

    install_args=(plugins install "$PLUGIN_SRC" --force)
    install_help=""
    if install_help="$(env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" \
        "$OPENCLAW_BIN" plugins install --help 2>/dev/null)" \
        && help_lists_flag "$install_help" "--accept-capabilities"; then
        install_args+=(--accept-capabilities)
    fi

    # Use whichever allowlist the operator already configured; OpenClaw rejects
    # non-empty tools.allow and tools.alsoAllow in the same scope.
    if read_openclaw_config_json "$OPENCLAW_BIN" "$OPENCLAW_STATE_DIR" "tools.allow"; then
        allow_state="$OPENCLAW_CONFIG_STATE"
        allow_value="$OPENCLAW_CONFIG_VALUE"
        if [ "$allow_state" = "absent" ]; then
            allow_value="[]"
        fi
    else
        allow_state="error"
        allow_value=""
    fi

    also_allow_value=""
    also_allow_state="error"
    if [ "$allow_state" != "error" ]; then
        if read_openclaw_config_json "$OPENCLAW_BIN" "$OPENCLAW_STATE_DIR" "tools.alsoAllow"; then
            also_allow_state="$OPENCLAW_CONFIG_STATE"
            also_allow_value="$OPENCLAW_CONFIG_VALUE"
            if [ "$also_allow_state" = "absent" ]; then
                also_allow_value="[]"
            fi
        else
            also_allow_state="error"
            also_allow_value=""
        fi
    fi

    if [ "$allow_state" = "error" ] || [ "$also_allow_state" = "error" ]; then
        echo "ERROR: could not read effective tools allowlists via 'openclaw config get'; refusing a partial ws-ckpt installation" >&2
        exit 1
    fi

    if [ "$OPENCLAW_COMPAT_MODE" = "plain-json" ] \
        && root_config_uses_include "$OPENCLAW_CONFIG"; then
        echo "ERROR: $OPENCLAW_CONFIG uses \$include, but OpenClaw $OPENCLAW_VERSION cannot safely write plugin or config records; refusing a partial ws-ckpt installation. Upgrade OpenClaw before installing the plugin." >&2
        exit 1
    fi

    selection="$(node -e '
var OURS = ["ws-ckpt-checkpoint","ws-ckpt-rollback","ws-ckpt-list","ws-ckpt-delete","ws-ckpt-diff","ws-ckpt-config","ws-ckpt-status"];
function parse(state, raw) {
    if (state === "absent") return [];
    var value = JSON.parse(raw);
    if (!Array.isArray(value)) throw new Error("not an array");
    return value.map(String);
}
try {
    var allow = parse(process.argv[1], process.argv[2]);
    var alsoAllow = parse(process.argv[3], process.argv[4]);
    var useAllow = allow.length > 0;
    var field = useAllow ? "tools.allow" : "tools.alsoAllow";
    var state = useAllow ? process.argv[1] : process.argv[3];
    var current = useAllow ? allow : alsoAllow;
    var missing = OURS.filter(function (tool) { return !current.includes(tool); });
    if (missing.length === 0) process.exit(2);
    process.stdout.write([field, state === "absent" ? "1" : "0", JSON.stringify(current), JSON.stringify(current.concat(missing))].join("\n"));
} catch (error) { process.exit(3); }
' "$allow_state" "$allow_value" "$also_allow_state" "$also_allow_value" 2>/dev/null)" && rc=0 || rc=$?
    if [ "$rc" = "0" ]; then
        mapfile -t selected <<<"$selection"
        config_field="${selected[0]}"
        current_allow_absent="${selected[1]}"
        current_allow="${selected[2]}"
        merged_allow="${selected[3]}"
        current_allow_state="value"
        if [ "$current_allow_absent" = "1" ]; then
            current_allow_state="absent"
        fi
        if ! prepare_openclaw_config_set \
            "$OPENCLAW_BIN" "$OPENCLAW_STATE_DIR" "$OPENCLAW_CONFIG" \
            "$config_field" "$merged_allow" "$current_allow_state" "$current_allow"; then
            echo "ERROR: $OPENCLAW_CONFIG_WRITE_ERROR; refusing a partial ws-ckpt installation" >&2
            exit 1
        fi

        if ! env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" \
            "$OPENCLAW_BIN" "${OPENCLAW_CONFIG_SET_ARGS[@]}"; then
            echo "ERROR: could not add ws-ckpt tools to $config_field via 'openclaw config set'; refusing a partial ws-ckpt installation" >&2
            exit 1
        fi
    elif [ "$rc" != "2" ]; then
        echo "ERROR: 'openclaw config get' returned an invalid tools allowlist value; refusing a partial ws-ckpt installation" >&2
        printf 'tools.allow (%s): %s\ntools.alsoAllow (%s): %s\n' \
            "$allow_state" "$allow_value" "$also_allow_state" "$also_allow_value" >&2
        exit 1
    fi

    env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" \
        "$OPENCLAW_BIN" "${install_args[@]}"
    if ! env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" \
        "$OPENCLAW_BIN" plugins enable ws-ckpt; then
        echo "ERROR: could not enable ws-ckpt; plugin installation is incomplete" >&2
        exit 1
    fi

    access_key="plugins.entries.ws-ckpt.hooks.allowConversationAccess"
    if read_openclaw_config_json "$OPENCLAW_BIN" "$OPENCLAW_STATE_DIR" "$access_key"; then
        access_state="$OPENCLAW_CONFIG_STATE"
        access_value="$OPENCLAW_CONFIG_VALUE"
    else
        access_state="error"
        access_value=""
    fi
    if [ "$access_state" = "absent" ]; then
        access_value="null"
    elif [ "$access_state" = "error" ]; then
        echo "ERROR: could not read $access_key via 'openclaw config get'; conversation hooks are not ready" >&2
        printf '%s\n' "$access_value" >&2
        exit 1
    fi
    if ! prepare_openclaw_config_set \
        "$OPENCLAW_BIN" "$OPENCLAW_STATE_DIR" "$OPENCLAW_CONFIG" \
        "$access_key" true "$access_state" "$access_value"; then
        echo "ERROR: $OPENCLAW_CONFIG_WRITE_ERROR; could not grant ws-ckpt conversation access" >&2
        exit 1
    fi
    if ! env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" \
        "$OPENCLAW_BIN" "${OPENCLAW_CONFIG_SET_ARGS[@]}"; then
        echo "ERROR: could not set $access_key=true; turn-end auto-checkpoints require this permission. Plugin installation is incomplete." >&2
        exit 1
    fi
    if ! verify_openclaw_gateway_config "$OPENCLAW_BIN" "$OPENCLAW_STATE_DIR" "$OPENCLAW_CONFIG"; then
        echo "ERROR: ws-ckpt conversation access was saved in $OPENCLAW_CONFIG, but $OPENCLAW_GATEWAY_CONFIG_ERROR. Automatic restart was skipped. When idle, restart the gateway instance that uses this config with its own service manager, then rerun plugin installation with the same state dir and config. Gateway auto-checkpoints are not ready." >&2
        exit 1
    fi
    if [ "$OPENCLAW_GATEWAY_RESTART_NEEDED" = "1" ]; then
        echo "Restarting OpenClaw gateway to load ws-ckpt conversation access. This interrupts active Agent turns; install or update while idle."
        if ! env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" \
            OPENCLAW_CONFIG_PATH="$OPENCLAW_CONFIG" \
            "$OPENCLAW_BIN" gateway restart; then
            # The service may have stopped or been removed since the first probe.
            if ! verify_openclaw_gateway_config "$OPENCLAW_BIN" "$OPENCLAW_STATE_DIR" "$OPENCLAW_CONFIG" \
                || [ "$OPENCLAW_GATEWAY_RESTART_NEEDED" != "0" ]; then
                echo "ERROR: ws-ckpt conversation access was saved, but gateway restart failed. Gateway auto-checkpoints are not ready. Restore the gateway service, then rerun plugin installation when idle with the same state dir and config ($OPENCLAW_CONFIG); the saved permission will be reused and restart retried. ${OPENCLAW_GATEWAY_CONFIG_ERROR:-The selected gateway still requires a successful reload.}" >&2
                exit 1
            fi
        fi
    fi
    if [ "$OPENCLAW_GATEWAY_RESTART_NEEDED" = "0" ]; then
        echo "No running OpenClaw gateway needs reloading. Conversation access is saved in $OPENCLAW_CONFIG and takes effect at the next start using this config; offline --local auto-checkpoints are ready. Gateway restart was skipped or is no longer needed."
    fi
    echo "openclaw ws-ckpt plugin installed and enabled successfully (from $PLUGIN_SRC)"
    exit 0
fi

# 3. Fallback to skill install
if SKILL_SRC=$(find_skill_src); then
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: mkdir -p $SKILL_DST"
        echo "DRY-RUN: cp -pr $SKILL_SRC/. $SKILL_DST/"
        exit 0
    fi
    mkdir -p "$SKILL_DST"
    cp -pr "$SKILL_SRC"/. "$SKILL_DST/"
    echo "skill installed to $SKILL_DST (from $SKILL_SRC)"
else
    print_search_error
    exit 1
fi
