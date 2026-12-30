#!/usr/bin/env bash
# uninstall.sh — Remove tokenless plugin from Qwen Code via `qwen extensions uninstall`.
# Without qwen, only remove a verified legacy registration.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qwencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"

EXTENSION_NAME="tokenless"

QWEN_BIN="${QWEN_BIN:-}"
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"

echo "[${COMPONENT}] Uninstalling ${AGENT} plugin..."

if [ -z "$QWEN_BIN" ]; then
    QWEN_BIN="$(command -v qwen 2>/dev/null || true)"
fi

# Preview before any removal: the CLI path uninstalls the active
# extension and the manual fallback can remove registration files —
# a dry run must leave both in place.
if [ "$DRY_RUN" = "1" ]; then
    if [ -n "$QWEN_BIN" ] && command -v "$QWEN_BIN" &>/dev/null; then
        echo "DRY-RUN: $QWEN_BIN extensions uninstall $EXTENSION_NAME"
    fi
    echo "DRY-RUN: remove verified legacy registration files in ${HOME}/.qwen/extensions/${EXTENSION_NAME} (manual fallback)"
    echo "DRY-RUN: clean ${HOME}/.qwen/extension-enablement.json (manual fallback)"
    exit 0
fi

if [ -n "$QWEN_BIN" ] && command -v "$QWEN_BIN" &>/dev/null; then
    "$QWEN_BIN" extensions uninstall "$EXTENSION_NAME" 2>&1 || true
    # Verify rather than trust: the status above is swallowed because "was not
    # installed" and "refused" are indistinguishable by exit code alone, and the
    # caller deletes the adapter resources as soon as this script returns 0.
    if [ -e "${HOME}/.qwen/extensions/${EXTENSION_NAME}" ] || [ -L "${HOME}/.qwen/extensions/${EXTENSION_NAME}" ]; then
        echo "[${COMPONENT}] ERROR: ${HOME}/.qwen/extensions/${EXTENSION_NAME} is still there after 'extensions uninstall'." >&2
        echo "[${COMPONENT}] ${AGENT} plugin removal is incomplete; re-run this script once the CLI succeeds." >&2
        exit 1
    fi
    echo "[${COMPONENT}] ${AGENT} plugin removed via qwen CLI."
    exit 0
fi

echo "[${COMPONENT}] qwen CLI not found — falling back to manual cleanup."

QWEN_HOME="${HOME}/.qwen"
EXTENSION_DIR="$QWEN_HOME/extensions/$EXTENSION_NAME"

# A nested author or hook can have the same name as the extension. Check
# every record before unlinking anything and leave payloads to the Qwen CLI.
remove_legacy_registration() {
    if ! command -v python3 >/dev/null; then
        echo "[${COMPONENT}] Python 3 is required to verify legacy registrations without the Qwen CLI." >&2
        return 1
    fi
    python3 -I - "$EXTENSION_DIR" "$EXTENSION_NAME" <<'PY'
import json
import sys
from pathlib import Path


def unique_keys(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate key in extension registration")
    return record


directory = Path(sys.argv[1])
try:
    if directory.is_symlink() or not directory.is_dir():
        sys.exit("Expected a regular extension directory")
    files = list(directory.iterdir())
    for path in files:
        if path.name not in {"qwen-extension.json", ".qwen-extension-install.json"}:
            sys.exit(f"Preserving additional extension data at {path}")
        if path.is_symlink() or not path.is_file():
            sys.exit(f"Unexpected registration file at {path}")
        record = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys
        )
        if isinstance(record, dict) and record.get("type") == "link":
            sys.exit(f"Qwen CLI required for linked extension at {path}")
        if not isinstance(record, dict) or record.get("name") != sys.argv[2]:
            sys.exit(f"Cannot verify extension identity in {path}")

    for path in files:
        path.unlink()
    directory.rmdir()
except (OSError, ValueError) as error:
    sys.exit(str(error))
PY
}

if [ -e "$EXTENSION_DIR" ] || [ -L "$EXTENSION_DIR" ]; then
    if ! remove_legacy_registration; then
        echo "[${COMPONENT}] ERROR: could not clean up $EXTENSION_DIR safely." >&2
        echo "[${COMPONENT}] ${AGENT} plugin removal is incomplete; restore the qwen CLI and re-run this script." >&2
        exit 1
    fi
    echo "[${COMPONENT}] removed $EXTENSION_DIR"
fi

# Remove from extension-enablement.json if present.
ENABLEMENT_FILE="${QWEN_HOME}/extension-enablement.json"
if [ -f "$ENABLEMENT_FILE" ] && command -v jq &>/dev/null; then
    tmp="$(mktemp "${ENABLEMENT_FILE}.XXXXXX")"
    jq 'del(.tokenless)' "$ENABLEMENT_FILE" > "$tmp" && mv "$tmp" "$ENABLEMENT_FILE"
    echo "[${COMPONENT}] cleaned $ENABLEMENT_FILE"
fi

echo "[${COMPONENT}] manual cleanup complete."
