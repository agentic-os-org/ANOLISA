#!/usr/bin/env bash
# detect.sh — Check whether Command Code can load the Tokenless mod.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-cmd}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
MOD_SOURCE="$ADAPTER_DIR/cmd/tokenless.ts"

CMD_BIN="${CMD_BIN:-}"
if [ -z "$CMD_BIN" ]; then
    CMD_BIN="$(command -v cmd 2>/dev/null || true)"
fi

if [ -z "$CMD_BIN" ] || { [ ! -x "$CMD_BIN" ] && ! command -v "$CMD_BIN" >/dev/null 2>&1; }; then
    echo "[${COMPONENT}] ${AGENT}: cmd CLI not found" >&2
    exit 2
fi
if [ ! -f "$MOD_SOURCE" ]; then
    echo "[${COMPONENT}] ${AGENT}: mod source missing: ${MOD_SOURCE}" >&2
    exit 2
fi

VERSION="$("$CMD_BIN" --version 2>/dev/null || true)"
if [ -z "$VERSION" ]; then
    echo "[${COMPONENT}] ${AGENT}: cmd CLI did not report a version" >&2
    exit 2
fi

# Command Code resolves ~/.commandcode through HOME/USERPROFILE and reads no
# dedicated config-home variable, so TOKENLESS_CMD_MODS_DIR and COMMANDCODE_HOME
# are installer-side overrides the host never sees: a link outside the scanned
# directory is installed, but only "mods.paths" (or `cmd --mod`) makes it load.
# That setting lists mod files, not the directories holding them.
HOST_MODS_DIR="$HOME/.commandcode/mods"
MODS_DIR="${TOKENLESS_CMD_MODS_DIR:-${COMMANDCODE_HOME:-$HOME/.commandcode}/mods}"

# The warning below names a mod file the user has to copy into "mods.paths",
# and the host reads that setting from its own working directory with no shell
# to expand a tilde, so MODS_DIR has to be absolute before MOD_LINK is derived
# from it — the same normalization install.sh applies.
tilde="~"
case "$MODS_DIR" in
    /*) ;;
    "$tilde") MODS_DIR="$HOME" ;;
    "$tilde"/*) MODS_DIR="$HOME${MODS_DIR#"$tilde"}" ;;
    *) MODS_DIR="$(pwd)/$MODS_DIR" ;;
esac
# Collapse ./ and ../ while the directory exists to resolve against; a path
# that does not exist yet keeps the absolute form built above.
if [ -d "$MODS_DIR" ]; then
    MODS_DIR="$(cd "$MODS_DIR" && pwd)"
fi

MOD_LINK="$MODS_DIR/tokenless.ts"
if [ -L "$MOD_LINK" ] && [ "$MOD_LINK" -ef "$MOD_SOURCE" ]; then
    NOTE=""
    if [ "$MODS_DIR" != "$HOST_MODS_DIR" ]; then
        echo "[${COMPONENT}] WARNING: Command Code scans ${HOST_MODS_DIR}, not ${MODS_DIR}." >&2
        echo "[${COMPONENT}] WARNING: the ${AGENT} mod stays inactive until \"mods.paths\" in $HOME/.commandcode/settings.json lists the mod file ${MOD_LINK}, not its directory." >&2
        NOTE=", outside the directory Command Code scans"
    fi
    echo "[${COMPONENT}] ${AGENT}: ready (${VERSION}${NOTE})"
    exit 0
fi

echo "[${COMPONENT}] ${AGENT}: detected (${VERSION}), mod not installed"
exit 1
