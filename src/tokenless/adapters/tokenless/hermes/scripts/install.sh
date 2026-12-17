#!/usr/bin/env bash
# install.sh — Install tokenless plugin into Hermes Agent via symlink + enable.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-hermes}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
# A relative adapter root is interpreted by the caller, not by the plugin
# directory. Resolve it up front so the symlinks we create later point at the
# real source even when the path contains spaces.
# If it cannot be resolved, keep the original value so the source check below
# reports it with the usual diagnostic.
if [ "${ADAPTER_DIR#/}" = "$ADAPTER_DIR" ]; then
    resolved_adapter_dir="$(CDPATH='' cd -- "$ADAPTER_DIR" 2>/dev/null && pwd -P)" || resolved_adapter_dir=""
    [ -z "$resolved_adapter_dir" ] || ADAPTER_DIR="$resolved_adapter_dir"
fi
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_BIN="${HERMES_BIN:-}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
export PATH="$HOME/.local/bin:${HERMES_HOME%/}/bin:/usr/local/bin:$PATH"

PLUGIN_SRC="$ADAPTER_DIR/hermes"
PLUGIN_DST="${HERMES_HOME%/}/plugins/tokenless"

echo "[${COMPONENT}] Installing ${AGENT} plugin..."

if [ ! -d "$PLUGIN_SRC" ]; then
    echo "[${COMPONENT}] Plugin source not found: $PLUGIN_SRC" >&2
    exit 1
fi

if [ -z "$HERMES_BIN" ]; then
    HERMES_BIN="$(command -v hermes 2>/dev/null || true)"
fi

if [ ! -f "$PLUGIN_SRC/plugin.yaml" ] || [ ! -f "$PLUGIN_SRC/__init__.py" ]; then
    echo "[${COMPONENT}] Missing plugin.yaml or __init__.py in $PLUGIN_SRC" >&2
    exit 1
fi

if [ -L "$PLUGIN_DST" ] || { [ -e "$PLUGIN_DST" ] && [ ! -d "$PLUGIN_DST" ]; }; then
    echo "[${COMPONENT}] ERROR: expected a plugin directory at $PLUGIN_DST; inspect and move the conflicting entry before retrying." >&2
    exit 1
fi

# Check both entries before linking either one. A regular file or a link to
# another plugin may contain the user's only copy of a local customization.
missing=()
for name in __init__.py plugin.yaml; do
    entry="$PLUGIN_DST/$name"
    if [ -L "$entry" ] && [ "$entry" -ef "$PLUGIN_SRC/$name" ]; then
        continue
    fi
    if [ -e "$entry" ] || [ -L "$entry" ]; then
        if [ -L "$entry" ] && [ ! -e "$entry" ]; then
            reason="broken link"
        elif [ -L "$entry" ]; then
            reason="link to a different resource"
        else
            reason="existing local entry"
        fi
        echo "[${COMPONENT}] ERROR: $entry ($reason); inspect and move it aside before retrying." >&2
        exit 1
    fi
    missing+=("$name")
done

if [ "$DRY_RUN" = "1" ]; then
    echo "DRY-RUN: mkdir -p $PLUGIN_DST"
    for name in "${missing[@]+"${missing[@]}"}"; do
        echo "DRY-RUN: ln -s $PLUGIN_SRC/$name $PLUGIN_DST/"
    done
    if [ -n "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
        echo "DRY-RUN: HERMES_HOME=${HERMES_HOME%/} $HERMES_BIN plugins enable tokenless"
    else
        echo "DRY-RUN: hermes CLI not found; plugin would need manual enable"
    fi
    exit 0
fi

mkdir -p "$PLUGIN_DST"

# Link to the packaged files so upgrades are visible without reinstalling.
# Target the parent directory so ln uses the source basename. Without -f a
# new entry appearing after the checks above cannot be overwritten.
for name in "${missing[@]+"${missing[@]}"}"; do
    ln -s "$PLUGIN_SRC/$name" "$PLUGIN_DST/"
done

for name in __init__.py plugin.yaml; do
    if [ ! -L "$PLUGIN_DST/$name" ] || [ ! "$PLUGIN_DST/$name" -ef "$PLUGIN_SRC/$name" ]; then
        echo "[${COMPONENT}] ERROR: could not verify plugin link: $PLUGIN_DST/$name" >&2
        exit 1
    fi
done

echo "[${COMPONENT}] ${AGENT} plugin linked to $PLUGIN_DST (from $PLUGIN_SRC)."

# Enable via hermes CLI if available (adds to plugins.enabled in config.yaml)
if [ -n "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ]; then
    echo "[${COMPONENT}] Enabling ${AGENT} plugin..."
    HERMES_HOME="${HERMES_HOME%/}" "$HERMES_BIN" plugins enable tokenless || {
        echo "[${COMPONENT}] Warning: hermes plugins enable failed — enable manually via config.yaml."
    }
else
    echo "[${COMPONENT}] hermes CLI not found — add 'tokenless' to plugins.enabled in ${HERMES_HOME%/}/config.yaml."
fi
