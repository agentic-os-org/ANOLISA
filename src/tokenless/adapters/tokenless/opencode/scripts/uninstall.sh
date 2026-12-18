#!/usr/bin/env bash
# uninstall.sh — Remove only the OpenCode plugin link managed by Tokenless.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-opencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
# A pre-fix install (or an install from another relative cwd) may have linked
# straight to this unresolved value; keep it so is_managed_link below can
# still recognize and clean up a link it wrote, even once the source behind
# it is gone.
LEGACY_PLUGIN_SOURCE="$ADAPTER_DIR/opencode/plugin.js"
# A relative root is interpreted by the caller, so resolve it before it is used
# as a symlink target or compared with one. -P resolves physically, matching
# how the kernel would resolve the same path if it were already absolute —
# including a directory symlink followed by "..". If it cannot be resolved,
# keep the original value so the later source check reports it.
if [ "${ADAPTER_DIR#/}" = "$ADAPTER_DIR" ]; then
    resolved_adapter_dir="$(CDPATH='' cd -P -- "$ADAPTER_DIR" 2>/dev/null && pwd -P)" || resolved_adapter_dir=""
    [ -z "$resolved_adapter_dir" ] || ADAPTER_DIR="$resolved_adapter_dir"
fi
PLUGIN_SOURCE="$ADAPTER_DIR/opencode/plugin.js"
CONFIG_HOME="${TOKENLESS_OPENCODE_CONFIG_DIR:-${OPENCODE_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/opencode}}"
PLUGIN_LINK="$CONFIG_HOME/plugins/tokenless.js"

is_managed_link() {
    [ -L "$PLUGIN_LINK" ] && {
        [ "$PLUGIN_LINK" -ef "$PLUGIN_SOURCE" ] ||
            [ "$(readlink "$PLUGIN_LINK")" = "$PLUGIN_SOURCE" ] ||
            [ "$(readlink "$PLUGIN_LINK")" = "$LEGACY_PLUGIN_SOURCE" ]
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
