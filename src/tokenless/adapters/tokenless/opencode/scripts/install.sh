#!/usr/bin/env bash
# install.sh — Register Tokenless in OpenCode's global local-plugin directory.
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
    RESOLVED_ADAPTER_DIR="$(CDPATH='' cd -P -- "$ADAPTER_DIR" 2>/dev/null && pwd -P)" || RESOLVED_ADAPTER_DIR=""
    [ -z "$RESOLVED_ADAPTER_DIR" ] || ADAPTER_DIR="$RESOLVED_ADAPTER_DIR"
fi
PLUGIN_SOURCE="$ADAPTER_DIR/opencode/plugin.js"

OPENCODE_BIN="${OPENCODE_BIN:-}"
if [ -z "$OPENCODE_BIN" ]; then
    OPENCODE_BIN="$(command -v opencode 2>/dev/null || true)"
fi
if [ -z "$OPENCODE_BIN" ] || { [ ! -x "$OPENCODE_BIN" ] && ! command -v "$OPENCODE_BIN" >/dev/null 2>&1; }; then
    echo "[${COMPONENT}] opencode CLI not found — skipping ${AGENT} plugin installation."
    exit 0
fi
if [ ! -f "$PLUGIN_SOURCE" ]; then
    echo "[${COMPONENT}] ERROR: OpenCode plugin source not found: ${PLUGIN_SOURCE}" >&2
    exit 1
fi

CONFIG_HOME="${TOKENLESS_OPENCODE_CONFIG_DIR:-${OPENCODE_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/opencode}}"
PLUGIN_DIR="$CONFIG_HOME/plugins"
PLUGIN_LINK="$PLUGIN_DIR/tokenless.js"

is_managed_link() {
    [ -L "$PLUGIN_LINK" ] && {
        [ "$PLUGIN_LINK" -ef "$PLUGIN_SOURCE" ] ||
            [ "$(readlink "$PLUGIN_LINK")" = "$PLUGIN_SOURCE" ] ||
            [ "$(readlink "$PLUGIN_LINK")" = "$LEGACY_PLUGIN_SOURCE" ]
    }
}

repair_dangling_link=0
if [ -e "$PLUGIN_LINK" ] || [ -L "$PLUGIN_LINK" ]; then
    if is_managed_link; then
        if [ -e "$PLUGIN_LINK" ]; then
            echo "[${COMPONENT}] ${AGENT} plugin already installed at ${PLUGIN_LINK}."
            exit 0
        fi
        # A managed link that no longer resolves — written by a pre-fix
        # installer, or left dangling after the adapter root moved — is
        # ours to repair rather than leave broken.
        repair_dangling_link=1
    else
        echo "[${COMPONENT}] ERROR: refusing to replace unmanaged path: ${PLUGIN_LINK}" >&2
        exit 1
    fi
fi

if [ "${ANOLISA_DRY_RUN:-0}" = "1" ]; then
    # Every write the real path performs, conditionally where it acts
    # conditionally: the plugin directory is created only when it is missing,
    # while the link is the write that always follows.
    if [ ! -d "$PLUGIN_DIR" ]; then
        echo "DRY-RUN: mkdir -p ${PLUGIN_DIR}"
    fi
    if [ "$repair_dangling_link" = 1 ]; then
        echo "DRY-RUN: rm ${PLUGIN_LINK}"
    fi
    echo "DRY-RUN: ln -s ${PLUGIN_SOURCE} ${PLUGIN_LINK}"
    exit 0
fi

if [ "$repair_dangling_link" = 1 ]; then
    rm -f "$PLUGIN_LINK"
fi
mkdir -p "$PLUGIN_DIR"
ln -s "$PLUGIN_SOURCE" "$PLUGIN_LINK"
if ! is_managed_link; then
    echo "[${COMPONENT}] ERROR: failed to verify OpenCode plugin link: ${PLUGIN_LINK}" >&2
    exit 1
fi

echo "[${COMPONENT}] ${AGENT} plugin installed at ${PLUGIN_LINK}."
echo "[${COMPONENT}] Restart OpenCode to load the plugin."
