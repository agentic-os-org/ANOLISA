#!/usr/bin/env bash
# Deploy agent-sec-core Hermes plugin to ${HERMES_HOME:-~/.hermes}/plugins/
# Usage: ./scripts/deploy.sh [PLUGIN_DIR]
# Supports: fresh install / upgrade (keeps config.toml) / RPM post-install invocation

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_DIR="${1:-$(dirname "$SCRIPT_DIR")}"

# Convert to absolute path if relative
PLUGIN_DIR="$(cd "$PLUGIN_DIR" && pwd)"
SRC_DIR="$PLUGIN_DIR/src"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES_BIN="${HERMES_BIN:-hermes}"

TARGET_DIR="${HERMES_HOME%/}/plugins/agent-sec-core-hermes-plugin"

# 1. Pre-checks
command -v "$HERMES_BIN" >/dev/null 2>&1 || { echo "ERROR: hermes not found on PATH"; exit 1; }
command -v agent-sec-cli >/dev/null 2>&1 || { echo "ERROR: agent-sec-cli not found on PATH"; exit 1; }
[[ -f "$SRC_DIR/plugin.yaml" ]] || { echo "ERROR: plugin.yaml not found: $SRC_DIR"; exit 1; }

PLUGIN_VERSION=$(grep '^version:' "$SRC_DIR/plugin.yaml" | awk '{print $2}')
echo "Deploying plugin: agent-sec-core-hermes-plugin v${PLUGIN_VERSION}"
echo "  Source: $SRC_DIR"

# 2. Copy src/ contents to Hermes plugin directory
mkdir -p "$TARGET_DIR"
# config.toml holds the user's enforcement settings: keep it across upgrades and
# leave the shipped defaults next to it as config.toml.dist.
CONFIG="$TARGET_DIR/config.toml"
SAVED_CONFIG=""
if [[ -f "$CONFIG" ]]; then
    SAVED_CONFIG="$(mktemp)"
    cp -p "$CONFIG" "$SAVED_CONFIG"
    trap 'cp -p "$SAVED_CONFIG" "$CONFIG"; rm -f "$SAVED_CONFIG"' EXIT
fi
cp -rp "$SRC_DIR"/. "$TARGET_DIR/"
if [[ -n "$SAVED_CONFIG" ]]; then
    cp -p "$CONFIG" "$CONFIG.dist"
    cp -p "$SAVED_CONFIG" "$CONFIG"
    rm -f "$SAVED_CONFIG"
    trap - EXIT
    echo "  ✓ Kept existing config.toml (shipped defaults: config.toml.dist)"
    # A capability without a section is not registered, so append the ones this
    # release introduces. A duplicate table would invalidate the whole file, so
    # every way of defining one counts as present, and an inline
    # `capabilities = {...}` table cannot be extended at all.
    if ! grep -qE '^[[:space:]]*capabilities[[:space:]]*=' "$CONFIG"; then
        while IFS= read -r cap; do
            key="(\"$cap\"|'$cap'|$cap)"
            # [capabilities.<id>] table header
            grep -qE "^[[:space:]]*\[[[:space:]]*capabilities[[:space:]]*\.[[:space:]]*${key}[[:space:]]*\][[:space:]]*(#.*)?\$" "$CONFIG" && continue
            # dotted key, or inline table under [capabilities]
            grep -qE "^[[:space:]]*(capabilities[[:space:]]*\.[[:space:]]*)?${key}[[:space:]]*[.=]" "$CONFIG" && continue
            {
                echo
                awk -v header="[capabilities.$cap]" \
                    '$0 == header {found = 1; print; next} /^\[/ {found = 0} found && NF' \
                    "$CONFIG.dist"
            } >>"$CONFIG"
            echo "  + Added new section [capabilities.$cap] to config.toml"
        done < <(sed -n 's/^\[capabilities\.\(.*\)\]$/\1/p' "$CONFIG.dist")
    fi
fi

echo "  ✓ Plugin installed to $TARGET_DIR"

# 3. Enable plugin
HERMES_HOME="${HERMES_HOME%/}" "$HERMES_BIN" plugins enable agent-sec-core-hermes-plugin
echo ""
echo "Note: Please restart Hermes to load the plugin"
