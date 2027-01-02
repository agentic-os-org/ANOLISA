#!/usr/bin/env bash
# uninstall.sh — Remove the native Tokenless plugin from Qoder CLI.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qoder}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"

# Treat an unset, empty or relative HOME as unknown, as codex/scripts/_common.sh
# does. qodercli is then looked up on PATH only, and QODER_STORE stays empty.
USER_HOME="${HOME:-}"
case "$USER_HOME" in
    /*) ;;
    *) USER_HOME="" ;;
esac
QODER_STORE="${USER_HOME:+$USER_HOME/.qoder}"

find_qodercli() {
    local qoder_bin_dir latest_versioned candidate
    local -a versioned=()
    qoder_bin_dir="${QODER_STORE:+$QODER_STORE/bin/qodercli}"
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
echo "[${COMPONENT}] Removing ${AGENT} plugin..."

# Whether a user-scope tokenless registration is still on disk. Qoder keeps it in
# its own store under ~/.qoder, and it references this adapter directory, so the
# CLI is the only way to remove it — but its absence is not evidence about it.
qoder_registration_present() {
    [ -d "$QODER_STORE" ] || return 1
    # bin/ holds the CLI itself, never a plugin registration.
    grep -rq --exclude-dir=bin "tokenless@local" "$QODER_STORE" 2>/dev/null
}

if [ -z "$QODERCLI" ]; then
    # qodercli being unresolvable right now does not mean Qoder is gone, and the
    # caller deletes the shared adapter resources as soon as this script returns 0.
    # Reporting success while a registration survives would leave it aimed at a
    # path that no longer exists, and take the receipt — the only way back — with
    # it. Fail closed instead, and keep the plugin files so this can be retried.
    if [ -z "$QODER_STORE" ]; then
        # Without a usable HOME the store cannot be inspected, so its absence
        # proves nothing; do not fall through to the success exit below.
        echo "[${COMPONENT}] ERROR: qodercli not found and HOME is unset or not absolute, so the" >&2
        echo "[${COMPONENT}] ERROR: Qoder store cannot be checked for a tokenless@local registration." >&2
        echo "[${COMPONENT}] Plugin files were left in place; re-run with HOME set or qodercli on PATH." >&2
        exit 1
    fi
    if qoder_registration_present; then
        echo "[${COMPONENT}] ERROR: qodercli not found and a tokenless@local registration is still" >&2
        echo "[${COMPONENT}] ERROR: present under ${QODER_STORE}, so it cannot be confirmed removed." >&2
        echo "[${COMPONENT}] Plugin files were left in place; put qodercli back on PATH and re-run:" >&2
        echo "[${COMPONENT}]   qodercli plugins uninstall tokenless --scope user" >&2
        exit 1
    fi
    echo "[${COMPONENT}] qodercli not found and no tokenless registration is present under"
    echo "[${COMPONENT}] ${QODER_STORE}; nothing to unregister."
    exit 0
fi
for subcommand in list uninstall; do
    if ! "$QODERCLI" plugins "$subcommand" --help >/dev/null 2>&1; then
        echo "[${COMPONENT}] ERROR: qodercli lacks required 'plugins ${subcommand}' support" >&2
        exit 1
    fi
done
if ! command -v python3 >/dev/null 2>&1; then
    echo "[${COMPONENT}] ERROR: python3 is required to verify Qoder plugin state" >&2
    exit 1
fi

read_plugin_state() {
    local plugin_list_out
    if ! plugin_list_out="$("$QODERCLI" plugins list --json)"; then
        echo "[${COMPONENT}] ERROR: qodercli plugins list failed during uninstall" >&2
        return 1
    fi

    # Keep the JSON on stdin. Avoid apostrophes in the single-quoted Python below.
    python3 -c '
import json
import sys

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
    and item.get("id") == "tokenless@local"
    and item.get("scope") == "user"
]
if len(matches) > 1:
    print("multiple user-scoped tokenless@local entries found", file=sys.stderr)
    sys.exit(1)
print("present" if matches else "absent")
' <<<"$plugin_list_out"
}

if ! PLUGIN_STATE="$(read_plugin_state)"; then
    exit 1
fi
if [ "$PLUGIN_STATE" = "absent" ]; then
    echo "[${COMPONENT}] ${AGENT} plugin is already absent."
    exit 0
fi

# Preview before the removal: the CLI path unregisters the user-scoped
# plugin, so a dry run must leave the registration in place.
if [ "$DRY_RUN" = "1" ]; then
    echo "DRY-RUN: ${QODERCLI} plugins uninstall tokenless --scope user"
    exit 0
fi

if ! UNINSTALL_OUT="$("$QODERCLI" plugins uninstall tokenless --scope user 2>&1)"; then
    echo "[${COMPONENT}] ERROR: qodercli plugins uninstall failed" >&2
    echo "    Output: $UNINSTALL_OUT" >&2
    exit 1
fi
[ -z "$UNINSTALL_OUT" ] || echo "$UNINSTALL_OUT"

if ! PLUGIN_STATE="$(read_plugin_state)"; then
    exit 1
fi
if [ "$PLUGIN_STATE" != "absent" ]; then
    echo "[${COMPONENT}] ERROR: user-scoped tokenless plugin remains after uninstall" >&2
    exit 1
fi

echo "[${COMPONENT}] ${AGENT} plugin removed."
