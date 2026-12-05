#!/usr/bin/env bash
# install.sh — Register Tokenless in Command Code's user-scope mods directory.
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
    echo "[${COMPONENT}] cmd CLI not found — skipping ${AGENT} mod installation."
    exit 0
fi
if [ ! -f "$MOD_SOURCE" ]; then
    echo "[${COMPONENT}] ERROR: Command Code mod source not found: ${MOD_SOURCE}" >&2
    exit 1
fi

MODS_DIR="${TOKENLESS_CMD_MODS_DIR:-${COMMANDCODE_HOME:-$HOME/.commandcode}/mods}"

# Everything this script prints for the user to copy somewhere else — the
# "mods.paths" entry and the `cmd --mod` argument — is read by another process
# with its own working directory and no shell to expand a tilde, so MODS_DIR
# has to be absolute before MOD_LINK is derived from it.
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

# Command Code discovers user mods in ~/.commandcode/mods plus the mod files
# its own "mods.paths" setting lists; it reads neither TOKENLESS_CMD_MODS_DIR
# nor COMMANDCODE_HOME. Both variables only move this installer's link, so a
# link placed anywhere else is created but never loaded. "mods.paths" lists the
# mod files themselves, not the directories holding them: a directory entry
# makes the host report "configured mod path not found" and load nothing. Report
# all of that instead of a bare success the host cannot honour.
HOST_MODS_DIR="$HOME/.commandcode/mods"

# The remediation below is meant to be copied into a shell, so its path argument
# has to survive word splitting: $HOME may contain a space, and an unquoted path
# would arrive as several arguments and load nothing.
shell_quote() {
    printf "'%s'" "${1//\'/\'\\\'\'}"
}

# The settings entry below is pasted into JSON, so the path has to be a valid
# JSON string: a quote or a backslash in an install path would otherwise
# produce an entry the host cannot parse, while the install itself still looks
# like it succeeded. Every C0 character has to be escaped too -- POSIX allows
# all of them in a directory name -- so the whole U+0000-U+001F range is
# covered, not just the three that are easy to type.
json_string() {
    local rest=$1 out='' char code esc
    while [ -n "$rest" ]; do
        char=${rest:0:1}
        rest=${rest:1}
        case $char in
            \\) out+='\\' ;;
            '"') out+='\"' ;;
            *)
                # bash's printf reads a leading quote as "the next character,
                # numerically"; anything outside C0 -- including every byte of
                # a multibyte character -- is valid JSON as it stands.
                printf -v code '%d' "'$char" 2>/dev/null || code=32
                if [ "$code" -lt 32 ] 2>/dev/null; then
                    case $code in
                        8) out+='\b' ;;
                        9) out+='\t' ;;
                        10) out+='\n' ;;
                        12) out+='\f' ;;
                        13) out+='\r' ;;
                        *) printf -v esc '\\u%04x' "$code"; out+=$esc ;;
                    esac
                else
                    out+=$char
                fi
                ;;
        esac
    done
    printf '%s' "$out"
}

warn_when_not_host_scanned() {
    if [ "$MODS_DIR" = "$HOST_MODS_DIR" ]; then
        return 0
    fi
    echo "[${COMPONENT}] WARNING: Command Code scans ${HOST_MODS_DIR}, not ${MODS_DIR}." >&2
    echo "[${COMPONENT}] WARNING: TOKENLESS_CMD_MODS_DIR and COMMANDCODE_HOME only move this link; the ${AGENT} mod stays inactive until \"mods.paths\" in $HOME/.commandcode/settings.json lists the mod file itself, or it is loaded per session with: cmd --mod $(shell_quote "$MOD_LINK")" >&2
    echo "[${COMPONENT}] WARNING: add the file, not ${MODS_DIR} — a directory entry is rejected with \"configured mod path not found\":" >&2
    echo "[${COMPONENT}] WARNING:   {\"mods\": {\"paths\": [\"$(json_string "$MOD_LINK")\"]}}" >&2
}

is_managed_link() {
    [ -L "$MOD_LINK" ] && {
        [ "$MOD_LINK" -ef "$MOD_SOURCE" ] ||
            [ "$(readlink "$MOD_LINK")" = "$MOD_SOURCE" ]
    }
}

if [ -e "$MOD_LINK" ] || [ -L "$MOD_LINK" ]; then
    if is_managed_link; then
        echo "[${COMPONENT}] ${AGENT} mod already installed at ${MOD_LINK}."
        warn_when_not_host_scanned
        exit 0
    fi
    echo "[${COMPONENT}] ERROR: refusing to replace unmanaged path: ${MOD_LINK}" >&2
    exit 1
fi

if [ "${ANOLISA_DRY_RUN:-0}" = "1" ]; then
    echo "DRY-RUN: ln -s ${MOD_SOURCE} ${MOD_LINK}"
    exit 0
fi

mkdir -p "$MODS_DIR"
ln -s "$MOD_SOURCE" "$MOD_LINK"
if ! is_managed_link; then
    echo "[${COMPONENT}] ERROR: failed to verify Command Code mod link: ${MOD_LINK}" >&2
    exit 1
fi

echo "[${COMPONENT}] ${AGENT} mod installed at ${MOD_LINK}."
warn_when_not_host_scanned
if [ "$MODS_DIR" = "$HOST_MODS_DIR" ]; then
    echo "[${COMPONENT}] Start a new Command Code session (or run /reload) to load the mod."
else
    # A new session only loads mods from a location Command Code scans, so do
    # not promise one while this mod file is missing from "mods.paths".
    echo "[${COMPONENT}] After \"mods.paths\" in $HOME/.commandcode/settings.json lists ${MOD_LINK}, start a new Command Code session (or run /reload) to load the mod."
fi
