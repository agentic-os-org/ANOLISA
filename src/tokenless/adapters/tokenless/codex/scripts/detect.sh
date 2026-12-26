#!/usr/bin/env bash
# Detect whether the tokenless CLI is installed and functional.
#
# Output:
#   JSON on stdout:  {"installed": true, "status": "installable", "version": "0.1.0", "path": "/usr/bin/tokenless"}
#                    or {"installed": false, "status": "missing_prereqs"}
#
#   "installed" describes the tokenless *binary*. "status" describes the codex
#   adapter and is what `tokenless init` reads:
#     installable      a codex CLI can be resolved, so install.sh will register
#     missing_prereqs  no codex CLI can be resolved, so install.sh would print
#                      "skipping plugin registration" and exit 0 having changed
#                      nothing - offering that as installable reads as success
#   This script never asks codex whether the plugin is registered, so
#   "installable" is the most it can claim; install.sh is idempotent, so
#   re-running it against an already registered host is safe.
#
# Exit code: 0 either way (fail-open — plugin activation is controlled by capabilities)

set -euo pipefail

# Escape a value for interpolation into a JSON string.
#
# The jq branch at the bottom gets this from `jq --arg`; the no-jq fallback has
# to do it itself. A filesystem path may legally contain double quotes,
# backslashes and control characters, and interpolating one of those verbatim
# yields JSON that either fails to parse or silently decodes to a *different*
# path (a binary under a directory named `a\tb` came back as `a<TAB>b`).
# Builtins only, so the fallback still introduces no runtime dependency, and
# it produces the same escapes jq does: the five short forms JSON defines,
# \u00XX for the remaining C0 controls and for DEL, everything else passed
# through — which keeps multi-byte UTF-8 intact, because no UTF-8 continuation
# byte is below 0x80.
json_escape() {
    local s=$1
    local i ch hex oct

    # Backslash first: every substitution below introduces backslashes of its
    # own, and those must not be escaped a second time.
    s=${s//\\/\\\\}
    s=${s//\"/\\\"}
    s=${s//$'\b'/\\b}
    s=${s//$'\f'/\\f}
    s=${s//$'\n'/\\n}
    s=${s//$'\r'/\\r}
    s=${s//$'\t'/\\t}
    # The remaining C0 controls have no short form. Start at 1: a bash string
    # cannot hold NUL, and an empty search pattern matches at every position.
    # Build the byte to look for with `printf -v` rather than a command
    # substitution: 26 iterations of this loop would otherwise fork 26
    # subshells per escaped value, which dominated the cost of an ordinary
    # detection for no benefit.
    for (( i = 1; i < 32; i++ )); do
        case $i in 8 | 9 | 10 | 12 | 13) continue ;; esac
        printf -v oct '\\%03o' "$i"
        printf -v ch '%b' "$oct"
        printf -v hex '\\u%04x' "$i"
        s=${s//"$ch"/$hex}
    done
    s=${s//$'\177'/\\u007f}

    printf '%s' "$s"
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
source "$SCRIPT_DIR/_common.sh"

# The same resolution install.sh uses, so "installable" cannot promise a CLI the
# installer would then fail to find. An explicit CODEX_BIN is authoritative and
# an unusable pin resolves to "not found" rather than to some other codex.
# Resolved in a subshell with HOME defaulted: resolve_codex probes
# "$HOME/.local/bin", and a host without HOME must still get an answer instead
# of dying on an unbound variable.
CODEX_BIN="${CODEX_BIN:-}"
CODEX_CLI="$(HOME="${HOME:-}"; resolve_codex)"

STATUS="installable"
if [[ -z "$CODEX_CLI" ]]; then
    STATUS="missing_prereqs"
    echo "[tokenless] codex: no codex CLI resolved; the adapter cannot be registered" >&2
fi

TOKENLESS_BIN=""

# Search PATH first
if command -v tokenless >/dev/null 2>&1; then
    TOKENLESS_BIN="$(command -v tokenless)"
fi

# Fallback paths
if [[ -z "$TOKENLESS_BIN" ]]; then
    USER_HOME="${HOME:-}"
    case "$USER_HOME" in
        /*) ;;
        *) USER_HOME="" ;;
    esac
    USER_BIN=""
    USER_SHARE_BIN=""
    USER_LIB_BIN=""
    if [[ -n "$USER_HOME" ]]; then
        USER_BIN="$USER_HOME/.local/bin/tokenless"
        USER_SHARE_BIN="$USER_HOME/.local/share/anolisa/tokenless/tokenless"
        USER_LIB_BIN="$USER_HOME/.local/lib/anolisa/tokenless/tokenless"
    fi
    for fp in \
        "$USER_BIN" \
        "/usr/local/bin/tokenless" \
        "/usr/bin/tokenless" \
        "$USER_SHARE_BIN" \
        "$USER_LIB_BIN"; do
        if [[ -f "$fp" && -x "$fp" ]]; then
            TOKENLESS_BIN="$fp"
            break
        fi
    done
fi

if [[ -z "$TOKENLESS_BIN" ]]; then
    echo "{\"installed\": false, \"status\": \"${STATUS}\"}"
    exit 0
fi

# Verify it actually runs
VERSION="$("$TOKENLESS_BIN" --version 2>/dev/null || true)"
if [[ -z "$VERSION" ]]; then
    echo "{\"installed\": false, \"status\": \"${STATUS}\"}"
    exit 0
fi

# Extract version number
VERSION_CLEAN="$(echo "$VERSION" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || echo "unknown")"

# Use jq --arg to safely embed variables into JSON — avoids broken output
# when paths contain characters that need JSON escaping. The fallback below
# promises the same JSON, so it escapes through json_escape instead of
# interpolating the raw values.
if command -v jq &>/dev/null; then
  jq -n --arg ver "$VERSION_CLEAN" --arg p "$TOKENLESS_BIN" --arg st "$STATUS" \
    '{installed: true, status: $st, version: $ver, path: $p}'
else
  # No jq: escape by hand and emit with the shell's own printf, so this branch
  # depends on no external tool and stays parseable for any path. A path holding
  # a quote used to be interpolated raw, and the exit 0 that followed let a
  # caller read a registration nobody had verified.
  printf '{\n  "installed": true,\n  "status": "%s",\n  "version": "%s",\n  "path": "%s"\n}\n' \
    "$(json_escape "$STATUS")" \
    "$(json_escape "$VERSION_CLEAN")" \
    "$(json_escape "$TOKENLESS_BIN")"
fi
