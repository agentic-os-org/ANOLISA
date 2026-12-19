#!/usr/bin/env bash
# detect.sh — Check whether Qoder CLI supports the native plugin lifecycle.
#
# The exit code describes the *host CLI*, not the adapter:
#   0 = a qodercli supporting the plugin lifecycle is available
#   1 = qodercli is missing or lacks that lifecycle
#
# `tokenless init` therefore reads the JSON status published on stdout instead
# of the exit code. This script never asks qodercli whether the tokenless plugin
# is registered, so a compatible CLI yields "installable" — never "ready" — and
# an unusable CLI yields "missing_prereqs" rather than an offer to install:
#   {"status":"installable"}
#   {"status":"missing_prereqs"}
# install.sh is idempotent, so re-running it against a registered plugin is safe.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qoder}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"

# Treat an unset, empty or relative HOME as unknown, as codex/scripts/_common.sh
# does; only qodercli on PATH is searched then.
USER_HOME="${HOME:-}"
case "$USER_HOME" in
    /*) ;;
    *) USER_HOME="" ;;
esac
qoder_bin_dir="${USER_HOME:+$USER_HOME/.qoder/bin/qodercli}"

# Glob only the version suffix: an unquoted "$HOME/..." is split at spaces in
# the home path. This script is executed, never sourced, so switching nullglob
# off afterwards cannot affect a caller's shell.
versioned=()
if [ -n "$qoder_bin_dir" ]; then
    shopt -s nullglob
    # shellcheck disable=SC2206 # Intentional version glob expansion.
    versioned=("$qoder_bin_dir"/qodercli-${ANOLISA_QODER_VERSION:-*})
    shopt -u nullglob
fi
latest_versioned=""
# The length check keeps the pipeline away from an empty list, which is why it
# needs no `|| true` under pipefail.
if [ "${#versioned[@]}" -gt 0 ]; then
    latest_versioned="$(printf '%s\n' "${versioned[@]}" | sort -V | tail -1)"
fi

QODERCLI=""
for candidate in "$latest_versioned" \
                 "${qoder_bin_dir:+$qoder_bin_dir/qodercli}" \
                 "qodercli"; do
    [ -n "$candidate" ] || continue
    if [ -x "$candidate" ] || command -v "$candidate" >/dev/null 2>&1; then
        QODERCLI="$candidate"
        break
    fi
done

if [ -z "$QODERCLI" ]; then
    echo "[${COMPONENT}] ${AGENT}: qodercli not found in standard locations" >&2
    echo '{"status":"missing_prereqs"}'
    exit 1
fi

for subcommand in install list uninstall; do
    if ! "$QODERCLI" plugins "$subcommand" --help >/dev/null 2>&1; then
        echo "[${COMPONENT}] ${AGENT}: qodercli lacks 'plugins ${subcommand}' support" >&2
        echo '{"status":"missing_prereqs"}'
        exit 1
    fi
done

echo "[${COMPONENT}] ${AGENT}: detected compatible qodercli at ${QODERCLI}"
echo '{"status":"installable"}'
