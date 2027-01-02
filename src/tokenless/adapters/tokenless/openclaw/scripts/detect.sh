#!/usr/bin/env bash
# detect.sh — Inspect tokenless OpenClaw integration. Read-only.
#
# Reports OpenClaw CLI, tokenless plugin install state, runtime
# artifact (dist/index.js), and adapter resource. Exits 0 when the OpenClaw
# CLI and the tokenless plugin are both present; non-zero otherwise.
set -euo pipefail

COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
AGENT="${ANOLISA_TARGET:-openclaw}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"

# A minimal runner may omit HOME. Under `set -u` an unguarded expansion aborts
# this detector with exit 1 -- the same status it otherwise reports for "not
# installed but installable", so the crash would reach the caller as a verdict
# instead of as an error. Resolve HOME once and derive every user-scope path
# from it; an empty value skips those probes rather than guessing a path
# under /.
HOME_DIR="${HOME:-}"
USER_LOCAL_BIN="${HOME_DIR:+$HOME_DIR/.local/bin:}"

# Trim the trailing slashes of a configured state dir, and only those: every
# other byte the caller put in the name has to reach the probes unchanged.
#   - A bare "/" must survive as "/". `${dir%/}` collapses it to "", which is the
#     shape this detector reports for an unset HOME, so an explicitly configured
#     root would lose its /bin PATH entry and its /extensions probe and the
#     report would claim "HOME is unset" on a host that does have HOME.
#   - The result is written into the caller's variable with `printf -v` rather
#     than returned through a command substitution: bash deletes trailing
#     newlines from $(...), so a name ending in one would silently redirect
#     every probe to a directory that does not exist.
# strip_trailing_slashes <value> <destination variable name>
strip_trailing_slashes() {
    local dir="$1"
    while [ "${#dir}" -gt 1 ] && [ "${dir%/}" != "$dir" ]; do
        dir="${dir%/}"
    done
    printf -v "$2" '%s' "$dir"
}

OPENCLAW_HOME="${OPENCLAW_HOME:-${HOME_DIR:+$HOME_DIR/.openclaw}}"
OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR:-$OPENCLAW_HOME}"
strip_trailing_slashes "$OPENCLAW_HOME" OPENCLAW_HOME
strip_trailing_slashes "$OPENCLAW_STATE_DIR" OPENCLAW_STATE_DIR
OPENCLAW_BIN="${OPENCLAW_BIN:-}"
# `${OPENCLAW_STATE_DIR%/}/bin` joins a plain directory ("/opt/x" -> "/opt/x/bin")
# and a bare root ("/" -> "/bin") alike, which is what this PATH looked like
# before HOME became optional; the guard keeps an *unresolved* state dir out of
# PATH rather than smuggling "/bin" in for a host that configured nothing.
export PATH="${USER_LOCAL_BIN}${OPENCLAW_STATE_DIR:+${OPENCLAW_STATE_DIR%/}/bin:}/usr/local/bin:$PATH"

PLUGIN_ID="tokenless"
PLUGIN_SRC="$ADAPTER_DIR/openclaw"

line()  { printf '[%s] %s\n' "$COMPONENT" "$*"; }
field() { printf '[%s]   %-26s %s\n' "$COMPONENT" "$1" "$2"; }

PREREQ_MISSING=()
INSTALL_MISSING=()
note_prereq_missing() { PREREQ_MISSING+=("$1"); }
note_install_missing() { INSTALL_MISSING+=("$1"); }

if [ -z "$OPENCLAW_BIN" ]; then
    OPENCLAW_BIN="$(command -v openclaw 2>/dev/null || true)"
elif [[ "$OPENCLAW_BIN" != */* && "$OPENCLAW_BIN" != *\\* ]]; then
    # Resolve only external commands, excluding shell functions and builtins.
    OPENCLAW_BIN="$(type -P -- "$OPENCLAW_BIN" 2>/dev/null || true)"
fi

line "${AGENT} detect"
if [ -n "$OPENCLAW_BIN" ] && [ -x "$OPENCLAW_BIN" ]; then
    field "openclaw CLI" "present (${OPENCLAW_BIN})"
else
    field "openclaw CLI" "missing"
    note_prereq_missing "openclaw CLI"
fi

if [ -d "$OPENCLAW_STATE_DIR" ]; then
    field "openclaw home" "present (${OPENCLAW_STATE_DIR})"
else
    field "openclaw home" "not installed (${OPENCLAW_STATE_DIR:-HOME is unset})"
    note_install_missing "openclaw home"
fi

plugin_state="missing"
plugin_detail=""
plugin_note=""
if [ -n "$OPENCLAW_BIN" ] && [ -x "$OPENCLAW_BIN" ]; then
    plugins_json="$(env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" "$OPENCLAW_BIN" plugins list --json 2>/dev/null || true)"
    plugins_txt="$(env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" "$OPENCLAW_BIN" plugins list 2>/dev/null || true)"
    if grep -qE "\"id\"[[:space:]]*:[[:space:]]*\"${PLUGIN_ID}\"" <<<"$plugins_json" \
       || grep -qE "(^|[[:space:]])${PLUGIN_ID}([[:space:]]|$)" <<<"$plugins_txt"; then
        plugin_state="listed"
        plugin_detail="$PLUGIN_ID (openclaw plugins list)"
    fi
fi
if [ "$plugin_state" = "missing" ] && [ -n "$OPENCLAW_STATE_DIR" ] \
   && [ -d "${OPENCLAW_STATE_DIR%/}/extensions/${PLUGIN_ID}" ]; then
    # The CLI copies these entries into the extension directory and OpenClaw
    # loads them at startup. A directory that exists without them is an
    # incomplete install: reporting it as installed would skip the reinstall
    # that puts the files back. A dangling symlink counts as missing rather
    # than invalid: the actionable answer is the absent file, not its type.
    plugin_dir="${OPENCLAW_STATE_DIR%/}/extensions/${PLUGIN_ID}"
    plugin_detail="$plugin_dir"
    plugin_missing=()
    plugin_invalid=()
    for name in package.json openclaw.plugin.json dist/index.js; do
        entry="$plugin_dir/$name"
        if [ ! -e "$entry" ]; then
            plugin_missing+=("$name")
        elif [ ! -f "$entry" ]; then
            plugin_invalid+=("$name")
        fi
    done
    if [ ${#plugin_missing[@]} -eq 0 ] && [ ${#plugin_invalid[@]} -eq 0 ]; then
        plugin_state="installed"
    else
        plugin_state="incomplete"
        if [ ${#plugin_missing[@]} -gt 0 ]; then
            plugin_note="$plugin_note; missing ${plugin_missing[*]}"
        fi
        if [ ${#plugin_invalid[@]} -gt 0 ]; then
            plugin_note="$plugin_note; not a regular file: ${plugin_invalid[*]}"
        fi
    fi
fi
case "$plugin_state" in
    incomplete)
        field "${PLUGIN_ID} plugin" "incomplete (${plugin_detail})${plugin_note}"
        note_install_missing "${PLUGIN_ID} plugin"
        ;;
    missing)
        field "${PLUGIN_ID} plugin" "missing"
        note_install_missing "${PLUGIN_ID} plugin"
        ;;
    *)
        field "${PLUGIN_ID} plugin" "${plugin_state} (${plugin_detail})"
        ;;
esac

runtime_bin="$(command -v tokenless 2>/dev/null || true)"
if [ -n "$runtime_bin" ]; then
    field "tokenless binary" "present (${runtime_bin})"
else
    field "tokenless binary" "missing"
    note_prereq_missing "tokenless binary"
fi

if [ -d "$PLUGIN_SRC" ]; then
    field "adapter resource" "present (${PLUGIN_SRC})"
else
    field "adapter resource" "missing (${PLUGIN_SRC})"
    note_prereq_missing "adapter resource"
fi

if [ -f "$PLUGIN_SRC/dist/index.js" ]; then
    field "plugin build artifact" "present"
else
    field "plugin build artifact" "missing (${PLUGIN_SRC}/dist/index.js)"
    note_prereq_missing "plugin build artifact"
fi

if [ ${#PREREQ_MISSING[@]} -gt 0 ]; then
    line "${AGENT}: missing prerequisites (${PREREQ_MISSING[*]})"
    exit 2
fi
if [ ${#INSTALL_MISSING[@]} -gt 0 ]; then
    line "${AGENT}: not installed (ready to install)"
    exit 1
fi
line "${AGENT}: ready"
exit 0
