#!/usr/bin/env bash
# Wrapper entrypoint for postgres-admin operational diagnostics.
# Resolves symlinks portably and delegates safely to pg_diagnose.py with zero eval.

set -euo pipefail
unset CDPATH

SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
    DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
    TARGET="$(readlink "$SOURCE")"
    case "$TARGET" in
        /*) SOURCE="$TARGET" ;;
        *) SOURCE="$DIR/$TARGET" ;;
    esac
done
SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
DIAGNOSE_PY="$SCRIPT_DIR/pg_diagnose.py"
PYTHON_BIN="${PG_ADMIN_PYTHON:-python3}"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    printf 'error: python3 runtime not found (%s); install Python 3 or set PG_ADMIN_PYTHON\n' "$PYTHON_BIN" >&2
    exit 1
fi

if [ ! -f "$DIAGNOSE_PY" ]; then
    printf 'error: missing helper script: %s\n' "$DIAGNOSE_PY" >&2
    exit 1
fi

exec "$PYTHON_BIN" -B "$DIAGNOSE_PY" "$@"
