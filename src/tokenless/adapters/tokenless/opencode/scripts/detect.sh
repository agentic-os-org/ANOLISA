#!/usr/bin/env bash
# detect.sh — Check whether OpenCode can load the Tokenless local plugin.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-opencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
SCRIPT_ROOT="$(CDPATH='' cd -L -- "$(dirname -- "$0")/../.." && pwd -L)"
if [ ! -f "$SCRIPT_ROOT/common/lifecycle-paths.sh" ]; then
    echo "[${COMPONENT}] ERROR: missing shared path helper: $SCRIPT_ROOT/common/lifecycle-paths.sh" >&2
    exit 2
fi
# shellcheck disable=SC1091
source "$SCRIPT_ROOT/common/lifecycle-paths.sh"
RAW_PLUGIN_SOURCE="${ANOLISA_ADAPTER_DIR:-$SCRIPT_ROOT}/opencode/plugin.js"

OPENCODE_BIN="${OPENCODE_BIN:-}"
if [ -z "$OPENCODE_BIN" ]; then
    OPENCODE_BIN="$(command -v opencode 2>/dev/null || true)"
fi

if [ -z "$OPENCODE_BIN" ] || { [ ! -x "$OPENCODE_BIN" ] && ! command -v "$OPENCODE_BIN" >/dev/null 2>&1; }; then
    echo "[${COMPONENT}] ${AGENT}: opencode CLI not found" >&2
    exit 2
fi
if ! PLUGIN_SOURCE="$(tokenless_absolute_path "$RAW_PLUGIN_SOURCE")"; then
    echo "[${COMPONENT}] ERROR: cannot verify plugin source from relative ANOLISA_ADAPTER_DIR: $RAW_PLUGIN_SOURCE" >&2
    echo "[${COMPONENT}] Use the original working directory or an absolute ANOLISA_ADAPTER_DIR." >&2
    exit 2
fi
if [ ! -f "$PLUGIN_SOURCE" ]; then
    echo "[${COMPONENT}] ${AGENT}: plugin source missing: ${PLUGIN_SOURCE}" >&2
    exit 2
fi

# Quote the executable so a path containing spaces stays one shell word;
# an unquoted expansion would split it and report no version at all.
VERSION="$("$OPENCODE_BIN" --version 2>/dev/null || true)"
if [ -z "$VERSION" ]; then
    echo "[${COMPONENT}] ${AGENT}: opencode CLI did not report a version" >&2
    exit 2
fi

HOME_DIR="${HOME:-}"
CONFIG_ROOT="${XDG_CONFIG_HOME:-${HOME_DIR:+$HOME_DIR/.config}}"
CONFIG_HOME="${TOKENLESS_OPENCODE_CONFIG_DIR:-${OPENCODE_CONFIG_DIR:-${CONFIG_ROOT:+$CONFIG_ROOT/opencode}}}"
if [ -z "$CONFIG_HOME" ]; then
    echo "[${COMPONENT}] ${AGENT}: detected (${VERSION}), plugin not installed (HOME is unset)."
    echo "[${COMPONENT}] Set XDG_CONFIG_HOME, OPENCODE_CONFIG_DIR, or TOKENLESS_OPENCODE_CONFIG_DIR."
    exit 1
fi
PLUGIN_LINK="$CONFIG_HOME/plugins/tokenless.js"
if tokenless_link_points_to "$PLUGIN_LINK" "$PLUGIN_SOURCE"; then
    echo "[${COMPONENT}] ${AGENT}: ready (${VERSION})"
    exit 0
fi

echo "[${COMPONENT}] ${AGENT}: detected (${VERSION}), plugin not installed"
exit 1
