#!/usr/bin/env bash
# uninstall.sh — Remove the tokenless plugin from QwenPaw.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qwenpaw}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
# Resolve the working directory like QwenPaw: QWENPAW_WORKING_DIR, else
# COPAW_WORKING_DIR, else a legacy ~/.copaw, else ~/.qwenpaw.
PLUGIN_ID="tokenless"
QWENPAW_WORKING_DIR="${QWENPAW_WORKING_DIR:-${COPAW_WORKING_DIR:-}}"
if [ -z "$QWENPAW_WORKING_DIR" ]; then
    if [ -d "$HOME/.copaw" ]; then QWENPAW_WORKING_DIR="$HOME/.copaw"; other="$HOME/.qwenpaw"; else QWENPAW_WORKING_DIR="$HOME/.qwenpaw"; other="$HOME/.copaw"; fi
    # ~/.copaw may have appeared or vanished since the plugin was installed:
    # prefer the default location that actually holds it.
    if [ ! -d "$QWENPAW_WORKING_DIR/plugins/$PLUGIN_ID" ] && [ -d "$other/plugins/$PLUGIN_ID" ]; then
        QWENPAW_WORKING_DIR="$other"
    fi
fi
QWENPAW_BIN="${QWENPAW_BIN:-}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
export PATH="${QWENPAW_HOME:-$HOME/.qwenpaw}/bin:$HOME/.local/bin:/usr/local/bin:$PATH"

PLUGIN_DST="${QWENPAW_WORKING_DIR%/}/plugins/${PLUGIN_ID}"
PLUGIN_SRC="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"

echo "[${COMPONENT}] Uninstalling ${AGENT} plugin..."

if [ -z "$QWENPAW_BIN" ]; then
    QWENPAW_BIN="$(command -v qwenpaw 2>/dev/null || true)"
fi

if [ ! -d "$PLUGIN_DST" ] && [ ! -L "$PLUGIN_DST" ]; then
    echo "[${COMPONENT}] no ${PLUGIN_ID} plugin is installed in $PLUGIN_DST. Set QWENPAW_WORKING_DIR if QwenPaw uses another working directory."
    exit 0
fi

unverified_plugin() {
    echo "[${COMPONENT}] $1 Leaving $PLUGIN_DST in place." >&2
    echo "[${COMPONENT}] Inspect that path. If it belongs to another plugin or is no longer needed, move it aside and retry." >&2
    exit 1
}

# The directory name alone says nothing about who supplied the plugin. The
# release version can differ when an older ANOLISA bundle is still installed.
manifest="$PLUGIN_DST/plugin.json"
if [ ! -d "$PLUGIN_DST" ]; then
    unverified_plugin "The plugin symlink does not resolve to a directory: $PLUGIN_DST."
elif [ -L "$manifest" ]; then
    unverified_plugin "The plugin manifest is a symlink: $manifest."
elif [ ! -e "$manifest" ]; then
    unverified_plugin "The plugin manifest is missing: $manifest."
elif [ ! -f "$manifest" ]; then
    unverified_plugin "The plugin manifest is not a regular file: $manifest."
fi

is_python() {
    [ -n "$1" ] && command -v -- "$1" >/dev/null 2>&1 && "$1" --version 2>&1 | grep -q '^Python '
}

# Prefer the same interpreter as install.sh. Reading JSON needs only the
# standard library, so a system Python also works when the CLI is unavailable.
python="${QWENPAW_PYTHON:-}"
if [ -z "$python" ]; then
    if [ -x "$QWENPAW_BIN" ] && [ -r "$QWENPAW_BIN" ]; then
        python="$(sed -n '1{s/^#![[:space:]]*//p; q;}' "$QWENPAW_BIN" 2>/dev/null || true)"
        case "$python" in
            /usr/bin/env\ *) python="$(command -v -- "${python#/usr/bin/env }" 2>/dev/null || true)" ;;
        esac
    fi
    if ! is_python "$python"; then
        python="python3"
    fi
fi
if ! is_python "$python"; then
    echo "[${COMPONENT}] Python is required to verify plugin ownership. Set QWENPAW_PYTHON to an available Python executable and retry. Leaving $PLUGIN_DST in place." >&2
    exit 1
fi

if ! owned_identity="$("$python" -I - "$manifest" "$PLUGIN_ID" "$PLUGIN_DST" <<'PY'
import json
import os
import sys

try:
    plugin = os.lstat(sys.argv[3])
    with open(sys.argv[1], encoding="utf-8") as manifest_file:
        manifest = json.load(manifest_file)
except (OSError, ValueError) as error:
    sys.exit(str(error))
if not isinstance(manifest, dict):
    sys.exit("Expected an object in the installed QwenPaw plugin manifest")

entry = manifest.get("entry")
managed = (
    manifest.get("id") == sys.argv[2]
    and manifest.get("author") == "ANOLISA"
    and isinstance(entry, dict)
    and entry.get("backend") == "plugin.py"
)
if managed:
    print(f"{plugin.st_dev}:{plugin.st_ino}")
PY
)"; then
    unverified_plugin "Cannot read or parse the installed plugin manifest: $manifest."
fi
if [ -z "$owned_identity" ]; then
    echo "[${COMPONENT}] Leaving a different ${PLUGIN_ID} plugin in place: $PLUGIN_DST"
    exit 0
fi

# A derivative can retain the upstream manifest. A link must refer to this
# bundle, and a legacy copied bundle must still have the same backend.
if [ -L "$PLUGIN_DST" ]; then
    if ! [ "$PLUGIN_DST" -ef "$PLUGIN_SRC" ]; then
        echo "[${COMPONENT}] Leaving a plugin link to a different bundle in place: $PLUGIN_DST"
        exit 0
    fi
elif [ -L "$PLUGIN_DST/plugin.py" ] || ! cmp -s "$PLUGIN_SRC/plugin.py" "$PLUGIN_DST/plugin.py"; then
    echo "[${COMPONENT}] Leaving a plugin with a different backend in place: $PLUGIN_DST"
    exit 0
fi

require_same_plugin() {
    local identity
    if ! identity="$("$python" -I -c 'import os, sys; s = os.lstat(sys.argv[1]); print(f"{s.st_dev}:{s.st_ino}")' "$PLUGIN_DST" 2>/dev/null)" || \
            [ "$identity" != "$owned_identity" ]; then
        unverified_plugin "The plugin path was replaced during uninstall: $PLUGIN_DST."
    fi
}

if [ "$DRY_RUN" = "1" ]; then
    if [ -x "$QWENPAW_BIN" ]; then
        echo "DRY-RUN: QWENPAW_WORKING_DIR=${QWENPAW_WORKING_DIR%/} $QWENPAW_BIN plugin uninstall ${PLUGIN_ID}"
    elif [ -L "$PLUGIN_DST" ]; then
        echo "DRY-RUN: rm -- $PLUGIN_DST"
    else
        echo "DRY-RUN: qwenpaw CLI not found; skip CLI uninstall"
        echo "DRY-RUN: rm -rf -- $PLUGIN_DST"
    fi
    exit 0
fi

require_same_plugin
if [ -x "$QWENPAW_BIN" ]; then
    # The CLI hot-unloads the plugin and exits 0 even when it fails.
    cli_output="$(printf 'y\n' | QWENPAW_WORKING_DIR="${QWENPAW_WORKING_DIR%/}" "$QWENPAW_BIN" plugin uninstall "$PLUGIN_ID" 2>&1)" || true
    [ -z "$cli_output" ] || printf '%s\n' "$cli_output"
    if [ -e "$PLUGIN_DST" ] || [ -L "$PLUGIN_DST" ]; then
        require_same_plugin
        if [ -L "$PLUGIN_DST" ]; then
            # QwenPaw 2.0's offline command uses rmtree on the link itself.
            # The live API uses a different diagnostic. An ambiguous result
            # must keep the link so the receipt-driven uninstall can retry.
            if grep -Fxq '❌ Failed to uninstall plugin: Cannot call rmtree on a symbolic link' <<< "$cli_output"; then
                rm -- "$PLUGIN_DST"
            else
                echo "[${COMPONENT}] qwenpaw plugin uninstall did not remove the link: $PLUGIN_DST." >&2
                echo "[${COMPONENT}] Stop QwenPaw and retry. If the CLI still cannot remove the verified link, remove just the link while QwenPaw is stopped, then retry." >&2
                exit 1
            fi
        elif [ -e "$manifest" ] || [ -L "$manifest" ]; then
            echo "[${COMPONENT}] qwenpaw plugin uninstall did not remove $manifest. Restart QwenPaw and run this script again." >&2
            exit 1
        else
            # Move an unregistered bundle out of the way before deleting it
            # so a cleanup error cannot make the next run verify a missing manifest.
            if ! cleanup="$(mktemp -d "${PLUGIN_DST%/*}/.tokenless-uninstall.XXXXXX")"; then
                unverified_plugin "Could not stage the unregistered plugin leftovers."
            fi
            if ! mv -- "$PLUGIN_DST" "$cleanup/plugin"; then
                rmdir -- "$cleanup"
                unverified_plugin "Could not stage the unregistered plugin leftovers."
            fi
            if ! rm -rf -- "$cleanup"; then
                echo "[${COMPONENT}] The plugin is unregistered. Remove the remaining files at $cleanup and retry." >&2
                exit 1
            fi
        fi
    fi
elif [ -L "$PLUGIN_DST" ]; then
    rm -- "$PLUGIN_DST"
else
    echo "[${COMPONENT}] qwenpaw CLI not found. Removing $PLUGIN_DST directly. Restart QwenPaw if it is running." >&2
    rm -rf -- "$PLUGIN_DST"
fi

echo "[${COMPONENT}] ${AGENT} plugin uninstalled."
