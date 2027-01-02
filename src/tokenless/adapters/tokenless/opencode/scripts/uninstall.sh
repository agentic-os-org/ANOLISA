#!/usr/bin/env bash
# uninstall.sh — Remove only the OpenCode plugin link managed by Tokenless.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-opencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
SCRIPT_ROOT="$(CDPATH='' cd -L -- "$(dirname -- "$0")/../.." && pwd -L)"
if [ ! -f "$SCRIPT_ROOT/common/lifecycle-paths.sh" ]; then
    echo "[${COMPONENT}] ERROR: missing shared path helper: $SCRIPT_ROOT/common/lifecycle-paths.sh" >&2
    exit 1
fi
# shellcheck disable=SC1091
source "$SCRIPT_ROOT/common/lifecycle-paths.sh"
RAW_PLUGIN_SOURCE="${ANOLISA_ADAPTER_DIR:-$SCRIPT_ROOT}/opencode/plugin.js"
CONFIG_HOME="${TOKENLESS_OPENCODE_CONFIG_DIR:-${OPENCODE_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/opencode}}"
PLUGIN_LINK="$CONFIG_HOME/plugins/tokenless.js"

is_managed_link() {
    [ -L "$PLUGIN_LINK" ] || return 1
    tokenless_link_points_to "$PLUGIN_LINK" "$PLUGIN_SOURCE" && return 0
    local target
    target="$(readlink "$PLUGIN_LINK")" || return 1
    # Uninstall can recover a dangling managed target, including the literal
    # relative target written by older installers.
    [ "$target" = "$PLUGIN_SOURCE" ] || [ "$target" = "$RAW_PLUGIN_SOURCE" ]
}

if [ ! -e "$PLUGIN_LINK" ] && [ ! -L "$PLUGIN_LINK" ]; then
    echo "[${COMPONENT}] ${AGENT} plugin is already absent."
    exit 0
fi
PLUGIN_SOURCE="$(tokenless_absolute_path "$RAW_PLUGIN_SOURCE")" || PLUGIN_SOURCE="$RAW_PLUGIN_SOURCE"
if ! is_managed_link; then
    if [ -L "$PLUGIN_LINK" ] && [[ "$RAW_PLUGIN_SOURCE" != /* ]] && [ ! -f "$PLUGIN_SOURCE" ]; then
        echo "[${COMPONENT}] ERROR: cannot verify plugin link from relative ANOLISA_ADAPTER_DIR: ${PLUGIN_LINK}" >&2
        echo "[${COMPONENT}] Use the original working directory or an absolute ANOLISA_ADAPTER_DIR." >&2
        exit 1
    fi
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
