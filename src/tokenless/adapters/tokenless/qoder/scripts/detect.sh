#!/usr/bin/env bash
# detect.sh — Check whether Qoder CLI supports the native plugin lifecycle.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qoder}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"

versioned_bins=()
if [ -n "${ANOLISA_QODER_VERSION:-}" ]; then
    versioned_bin="$HOME/.qoder/bin/qodercli/qodercli-$ANOLISA_QODER_VERSION"
    if [ -f "$versioned_bin" ] && [ -x "$versioned_bin" ]; then
        versioned_bins+=("$versioned_bin")
    fi
else
    for versioned_bin in "$HOME/.qoder/bin/qodercli/qodercli-"*; do
        if [ -f "$versioned_bin" ] && [ -x "$versioned_bin" ]; then
            versioned_bins+=("$versioned_bin")
        fi
    done
fi
latest_versioned=""
if [ ${#versioned_bins[@]} -gt 0 ]; then
    latest_versioned="$(printf '%s\n' "${versioned_bins[@]}" | sort -V | tail -1)"
fi

QODERCLI=""
for candidate in "$latest_versioned" \
                 "$HOME/.qoder/bin/qodercli/qodercli" \
                 "qodercli"; do
    [ -n "$candidate" ] || continue
    if [ -x "$candidate" ] || command -v "$candidate" >/dev/null 2>&1; then
        QODERCLI="$candidate"
        break
    fi
done

if [ -z "$QODERCLI" ]; then
    echo "[${COMPONENT}] ${AGENT}: qodercli not found in standard locations" >&2
    exit 1
fi

for subcommand in install list uninstall; do
    if ! "$QODERCLI" plugins "$subcommand" --help >/dev/null 2>&1; then
        echo "[${COMPONENT}] ${AGENT}: qodercli lacks 'plugins ${subcommand}' support" >&2
        exit 1
    fi
done

echo "[${COMPONENT}] ${AGENT}: detected compatible qodercli at ${QODERCLI}"
