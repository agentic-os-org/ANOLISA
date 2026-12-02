#!/usr/bin/env bash
# uninstall.sh — Remove only the OpenCode plugin link managed by Tokenless.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-opencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
PLUGIN_SOURCE="$ADAPTER_DIR/opencode/plugin.js"
resolve_config_home() {
    if [ -n "${TOKENLESS_OPENCODE_CONFIG_DIR:-}" ]; then
        printf '%s' "$TOKENLESS_OPENCODE_CONFIG_DIR"
    elif [ -n "${OPENCODE_CONFIG_DIR:-}" ]; then
        printf '%s' "$OPENCODE_CONFIG_DIR"
    elif [ -n "${XDG_CONFIG_HOME:-}" ]; then
        printf '%s/opencode' "$XDG_CONFIG_HOME"
    elif [ -n "${HOME:-}" ]; then
        printf '%s/.config/opencode' "$HOME"
    else
        return 1
    fi
}

if ! CONFIG_HOME="$(resolve_config_home)"; then
    echo "[${COMPONENT}] ERROR: cannot resolve the OpenCode config directory: set HOME, or an absolute TOKENLESS_OPENCODE_CONFIG_DIR / OPENCODE_CONFIG_DIR / XDG_CONFIG_HOME" >&2
    exit 1
fi
case "$CONFIG_HOME" in
    /*) ;;
    *)
        echo "[${COMPONENT}] ERROR: cannot resolve the OpenCode config directory: expected an absolute path, got ${CONFIG_HOME}. Set HOME, or an absolute TOKENLESS_OPENCODE_CONFIG_DIR / OPENCODE_CONFIG_DIR / XDG_CONFIG_HOME" >&2
        exit 1
        ;;
esac
PLUGIN_LINK="$CONFIG_HOME/plugins/tokenless.js"

is_managed_link() {
    [ -L "$PLUGIN_LINK" ] && {
        [ "$PLUGIN_LINK" -ef "$PLUGIN_SOURCE" ] ||
            [ "$(readlink "$PLUGIN_LINK")" = "$PLUGIN_SOURCE" ]
    }
}

if [ ! -e "$PLUGIN_LINK" ] && [ ! -L "$PLUGIN_LINK" ]; then
    echo "[${COMPONENT}] ${AGENT} plugin is already absent."
    exit 0
fi
if ! is_managed_link; then
    echo "[${COMPONENT}] WARNING: leaving unmanaged path untouched: ${PLUGIN_LINK}" >&2
    exit 0
fi

# Preview before the removal, mirroring the installer's
# ANOLISA_DRY_RUN handling: a dry run must leave the live link in place.
if [ "${ANOLISA_DRY_RUN:-0}" = "1" ]; then
    echo "DRY-RUN: rm ${PLUGIN_LINK}"
    exit 0
fi

rm "$PLUGIN_LINK"
echo "[${COMPONENT}] ${AGENT} plugin removed."
