#!/usr/bin/env bash
# detect.sh — Check whether OpenCode can load the Tokenless local plugin.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-opencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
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
    echo "[${COMPONENT}] ${AGENT}: opencode CLI not found" >&2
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
# Ready means OpenCode can load the plugin, so only a link that resolves counts.
# A dangling link that install or uninstall still owns is reported as not installed.
if [ -L "$PLUGIN_LINK" ] && [ "$PLUGIN_LINK" -ef "$PLUGIN_SOURCE" ]; then
    echo "[${COMPONENT}] ${AGENT}: ready (${VERSION})"
    exit 0
fi

echo "[${COMPONENT}] ${AGENT}: detected (${VERSION}), plugin not installed"
exit 1
