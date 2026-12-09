#!/usr/bin/env bash
# uninstall.sh — Remove the tokenless plugin from QwenPaw.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qwenpaw}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
# Resolve implicit workspace and PATH defaults only under an absolute HOME.
PLUGIN_ID="tokenless"
HOME_DIR="${HOME:-}"
case "$HOME_DIR" in
    /*) ;;
    *) HOME_DIR="" ;;
esac
QWENPAW_WORKING_DIR="${QWENPAW_WORKING_DIR:-${COPAW_WORKING_DIR:-}}"
if [ -z "$QWENPAW_WORKING_DIR" ] && [ -n "$HOME_DIR" ]; then
    if [ -d "${HOME_DIR%/}/.copaw" ]; then
        QWENPAW_WORKING_DIR="${HOME_DIR%/}/.copaw"
        other="${HOME_DIR%/}/.qwenpaw"
    else
        QWENPAW_WORKING_DIR="${HOME_DIR%/}/.qwenpaw"
        other="${HOME_DIR%/}/.copaw"
    fi
    # ~/.copaw may have appeared or vanished since the plugin was installed:
    # prefer the default location that actually holds it.
    if [ ! -d "$QWENPAW_WORKING_DIR/plugins/$PLUGIN_ID" ] && [ -d "$other/plugins/$PLUGIN_ID" ]; then
        QWENPAW_WORKING_DIR="$other"
    fi
fi
if [ -z "$QWENPAW_WORKING_DIR" ]; then
    echo "[${COMPONENT}] QwenPaw working directory is unresolved. Set QWENPAW_WORKING_DIR, COPAW_WORKING_DIR, or an absolute HOME." >&2
    exit 1
fi
QWENPAW_BIN="${QWENPAW_BIN:-}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
QWENPAW_HOME_DIR="${QWENPAW_HOME:-${HOME_DIR:+${HOME_DIR%/}/.qwenpaw}}"
USER_LOCAL_BIN="${HOME_DIR:+${HOME_DIR%/}/.local/bin:}"
export PATH="${QWENPAW_HOME_DIR:+${QWENPAW_HOME_DIR%/}/bin:}${USER_LOCAL_BIN}/usr/local/bin${PATH:+:$PATH}"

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
    echo "[${COMPONENT}] Inspect that path. Once you confirm which plugin it is, remove it in QwenPaw or stop QwenPaw and move it aside, then retry this uninstaller." >&2
    exit 1
}

# The directory name and manifest identify a candidate, not its ownership.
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

if ! owned_identity="$("$python" -I - "$manifest" "$PLUGIN_ID" "$PLUGIN_DST" "$PLUGIN_SRC" <<'PY'
import filecmp
import json
import os
import re
import stat
import sys
from pathlib import Path


def bundle_entries(root):
    entries = {}
    directories = [root]
    while directories:
        for path in directories.pop().iterdir():
            relative = path.relative_to(root)
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                # Importing plugin.py can generate a cache in only one copy.
                # Keep any other file in the comparison, even inside this cache.
                if relative == Path("__pycache__") and all(
                    stat.S_ISREG(child.lstat().st_mode)
                    and re.fullmatch(r"plugin\.cpython-\d+(?:\.opt-[12])?\.pyc", child.name)
                    for child in path.iterdir()
                ):
                    continue
                entries[relative] = None
                directories.append(path)
            elif stat.S_ISREG(mode):
                # install.sh adds this receipt marker to published bundles. It
                # is local ownership metadata, not part of the adapter bundle,
                # so it must not make an otherwise matching plugin appear
                # foreign during uninstall.
                if relative == Path(".tokenless-owner"):
                    continue
                entries[relative] = path
            else:
                raise ValueError(f"Bundle contains a non-regular entry: {path}")
    return entries


def matches_bundle(source, installed):
    expected = bundle_entries(source)
    actual = bundle_entries(installed)
    if expected.keys() != actual.keys():
        return False
    for relative, path in expected.items():
        other = actual[relative]
        if path is None or other is None:
            if path is not other:
                return False
        elif not filecmp.cmp(path, other, shallow=False):
            return False
    return True


manifest_path, plugin_id, installed_path, source_path = sys.argv[1:]
try:
    plugin = os.lstat(installed_path)
    with open(manifest_path, encoding="utf-8") as manifest_file:
        manifest = json.load(manifest_file)
except (OSError, ValueError) as error:
    sys.exit(str(error))
if not isinstance(manifest, dict):
    sys.exit("Expected an object in the installed QwenPaw plugin manifest")

author = manifest.get("author")
if isinstance(author, str) and author.strip() and author != "ANOLISA":
    sys.exit(0)
entry = manifest.get("entry")
if (
    manifest.get("id") != plugin_id
    or author != "ANOLISA"
    or not isinstance(entry, dict)
    or entry.get("backend") != "plugin.py"
):
    sys.exit(f"Cannot verify the installed plugin identity from {manifest_path}.")

try:
    if stat.S_ISLNK(plugin.st_mode):
        if not os.path.samefile(installed_path, source_path):
            sys.exit(f"The plugin link does not point to this adapter bundle: {source_path}.")
    # A copied bundle can retain the ANOLISA attribution and backend while
    # adding a frontend or other user files. An older release may also differ.
    elif not matches_bundle(Path(source_path), Path(installed_path)):
        sys.exit(f"The installed plugin differs from this adapter bundle: {source_path}.")
except (OSError, ValueError) as error:
    sys.exit(str(error))

print(f"{plugin.st_dev}:{plugin.st_ino}")
PY
)"; then
    unverified_plugin "Cannot verify ownership of the installed QwenPaw plugin."
fi
if [ -z "$owned_identity" ]; then
    echo "[${COMPONENT}] Leaving a different ${PLUGIN_ID} plugin in place: $PLUGIN_DST"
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
