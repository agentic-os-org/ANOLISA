#!/usr/bin/env bash
# install.sh — Install the native Tokenless plugin for Qoder CLI.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qoder}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
PLUGIN_DIR="$ADAPTER_DIR/qoder"
PLUGIN_JSON="$PLUGIN_DIR/.qoder-plugin/plugin.json"

# Treat an unset, empty or relative HOME as unknown, as codex/scripts/_common.sh
# does; only qodercli on PATH is searched then.
USER_HOME="${HOME:-}"
case "$USER_HOME" in
    /*) ;;
    *) USER_HOME="" ;;
esac

find_qodercli() {
    local qoder_bin_dir latest_versioned candidate
    local -a versioned=()
    qoder_bin_dir="${USER_HOME:+$USER_HOME/.qoder/bin/qodercli}"
    # Glob only the version suffix: an unquoted "$HOME/..." is split at spaces
    # in the home path. This script is executed, never sourced, so switching
    # nullglob off afterwards cannot affect a caller's shell.
    if [ -n "$qoder_bin_dir" ]; then
        shopt -s nullglob
        # shellcheck disable=SC2206 # Intentional version glob expansion.
        versioned=("$qoder_bin_dir"/qodercli-${ANOLISA_QODER_VERSION:-*})
        shopt -u nullglob
    fi
    latest_versioned=""
    # The length check keeps the pipeline away from an empty list, which is
    # why it needs no `|| true` under pipefail.
    if [ "${#versioned[@]}" -gt 0 ]; then
        latest_versioned="$(printf '%s\n' "${versioned[@]}" |
            sort -V | tail -1)"
    fi

    for candidate in "$latest_versioned" \
                     "${qoder_bin_dir:+$qoder_bin_dir/qodercli}" \
                     "qodercli"; do
        [ -n "$candidate" ] || continue
        if [ -x "$candidate" ] || command -v "$candidate" >/dev/null 2>&1; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

QODERCLI="$(find_qodercli || true)"
if [ -z "$QODERCLI" ]; then
    echo "[${COMPONENT}] ERROR: qodercli not found, aborting plugin registration" >&2
    echo "    Install Qoder CLI first: https://qoder.com/cli" >&2
    exit 1
fi

for subcommand in install list uninstall; do
    if ! "$QODERCLI" plugins "$subcommand" --help >/dev/null 2>&1; then
        echo "[${COMPONENT}] ERROR: qodercli lacks required 'plugins ${subcommand}' support" >&2
        exit 1
    fi
done

if ! command -v python3 >/dev/null 2>&1; then
    echo "[${COMPONENT}] ERROR: python3 is required by the Tokenless hooks" >&2
    exit 1
fi
if [ ! -f "$PLUGIN_JSON" ]; then
    echo "[${COMPONENT}] ERROR: Qoder plugin manifest not found: ${PLUGIN_JSON}" >&2
    exit 1
fi

VERSION="$(PLUGIN_JSON="$PLUGIN_JSON" python3 - <<'PYEOF'
import json
import os

with open(os.environ["PLUGIN_JSON"], encoding="utf-8") as manifest_file:
    print(json.load(manifest_file).get("version", "unknown"))
PYEOF
)"

echo "[${COMPONENT}] Installing ${AGENT} plugin v${VERSION}..."

# Validation was added after the core plugin lifecycle commands. Keep it
# optional so older compatible clients can still install, while treating a
# validation failure as a malformed bundle when the capability exists.
if "$QODERCLI" plugins validate --help >/dev/null 2>&1; then
    if ! VALIDATE_OUT="$("$QODERCLI" plugins validate "$PLUGIN_DIR" 2>&1)"; then
        echo "[${COMPONENT}] ERROR: qodercli rejected the native plugin bundle" >&2
        echo "    Output: $VALIDATE_OUT" >&2
        exit 1
    fi
fi

if [ "$DRY_RUN" = "1" ]; then
    # Preview before the registration: the CLI path writes the user-scoped
    # plugin registration, so a dry run must leave qodercli's store untouched.
    echo "DRY-RUN: ${QODERCLI} plugins install ${PLUGIN_DIR} --scope user"
    exit 0
fi

echo "[${COMPONENT}] Registering native plugin with qodercli..."
if ! INSTALL_OUT="$("$QODERCLI" plugins install "$PLUGIN_DIR" --scope user 2>&1)"; then
    echo "[${COMPONENT}] ERROR: qodercli plugins install failed" >&2
    echo "    Output: $INSTALL_OUT" >&2
    exit 1
fi
[ -z "$INSTALL_OUT" ] || echo "$INSTALL_OUT"

if ! PLUGIN_LIST_OUT="$("$QODERCLI" plugins list --json)"; then
    echo "[${COMPONENT}] ERROR: qodercli plugins list failed after installation" >&2
    exit 1
fi

# Keep the JSON on stdin. Avoid apostrophes in the single-quoted Python below.
if ! python3 -c '
import json
import sys

expected_id = "tokenless@local"
try:
    inventory = json.loads(sys.stdin.buffer.read().decode("utf-8"))
except UnicodeDecodeError as error:
    print(f"invalid UTF-8 from qodercli plugins list at byte {error.start}", file=sys.stderr)
    sys.exit(1)
except json.JSONDecodeError as error:
    print(f"invalid JSON from qodercli plugins list: {error}", file=sys.stderr)
    sys.exit(1)

if isinstance(inventory, dict):
    inventory = inventory.get("plugins")
if not isinstance(inventory, list):
    print("qodercli plugin inventory is not a list", file=sys.stderr)
    sys.exit(1)

matches = [
    item
    for item in inventory
    if isinstance(item, dict)
    and item.get("id") == expected_id
    and item.get("scope") == "user"
]
if len(matches) != 1:
    print(
        f"expected exactly one user-scoped {expected_id} inventory entry, found {len(matches)}",
        file=sys.stderr,
    )
    sys.exit(1)

plugin = matches[0]
if plugin.get("enabled") is not True:
    print(f"{expected_id} is not enabled", file=sys.stderr)
    sys.exit(1)

resources = plugin.get("resources")
hooks = resources.get("hooks") if isinstance(resources, dict) else None
if not isinstance(hooks, list) or not hooks:
    print(f"{expected_id} loaded no hook resources", file=sys.stderr)
    sys.exit(1)
' <<<"$PLUGIN_LIST_OUT"
then
    echo "[${COMPONENT}] ERROR: installed Qoder plugin failed inventory verification" >&2
    exit 1
fi

echo "[${COMPONENT}] ${AGENT} plugin v${VERSION} installed and activated."
