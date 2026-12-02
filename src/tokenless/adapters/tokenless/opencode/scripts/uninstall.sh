#!/usr/bin/env bash
# uninstall.sh — Remove only the OpenCode plugin link managed by Tokenless.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-opencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
PLUGIN_SOURCE="$ADAPTER_DIR/opencode/plugin.js"
HOME_DIR="${HOME:-}"
case "$HOME_DIR" in
    /*) ;;
    *) HOME_DIR="" ;;
esac
TOKENLESS_CONFIG_DIR="${TOKENLESS_OPENCODE_CONFIG_DIR:-}"
case "$TOKENLESS_CONFIG_DIR" in
    /*) ;;
    *) TOKENLESS_CONFIG_DIR="" ;;
esac
OPENCODE_CONFIG_DIR_VALUE="${OPENCODE_CONFIG_DIR:-}"
case "$OPENCODE_CONFIG_DIR_VALUE" in
    /*) ;;
    *) OPENCODE_CONFIG_DIR_VALUE="" ;;
esac
XDG_CONFIG_HOME_VALUE="${XDG_CONFIG_HOME:-}"
case "$XDG_CONFIG_HOME_VALUE" in
    /*) ;;
    *) XDG_CONFIG_HOME_VALUE="" ;;
esac

if [ -z "$HOME_DIR" ] && [ -z "$TOKENLESS_CONFIG_DIR" ] &&
        [ -z "$OPENCODE_CONFIG_DIR_VALUE" ] && [ -z "$XDG_CONFIG_HOME_VALUE" ]; then
    echo "[${COMPONENT}] ERROR: cannot resolve the OpenCode config directory: set HOME, or an absolute TOKENLESS_OPENCODE_CONFIG_DIR / OPENCODE_CONFIG_DIR / XDG_CONFIG_HOME" >&2
    exit 1
fi

if [ -n "$TOKENLESS_CONFIG_DIR" ]; then
    CONFIG_HOME="$TOKENLESS_CONFIG_DIR"
elif [ -n "$OPENCODE_CONFIG_DIR_VALUE" ]; then
    CONFIG_HOME="$OPENCODE_CONFIG_DIR_VALUE"
elif [ -n "$XDG_CONFIG_HOME_VALUE" ]; then
    CONFIG_HOME="$XDG_CONFIG_HOME_VALUE/opencode"
else
    CONFIG_HOME="$HOME_DIR/.config/opencode"
fi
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
