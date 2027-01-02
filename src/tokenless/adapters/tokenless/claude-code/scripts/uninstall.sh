#!/usr/bin/env bash
# uninstall.sh — Remove the tokenless plugin and the anolisa marketplace via
# the official `claude plugin` CLI. Falls back to manual cleanup of the
# settings.json + plugin cache when claude is unavailable (e.g. RPM %preun
# running after the user uninstalled claude themselves).
set -euo pipefail

AGENT="${ANOLISA_TARGET:-claude-code}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"

MARKETPLACE_NAME="anolisa-${COMPONENT}"
PLUGIN_ID="${COMPONENT}@${MARKETPLACE_NAME}"

CLAUDE_BIN="${CLAUDE_BIN:-claude}"
SETTINGS="$HOME/.claude/settings.json"
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"

echo "[${COMPONENT}] Uninstalling ${AGENT} plugin..."

if [ "${ANOLISA_DRY_RUN:-0}" = "1" ]; then
    # Preview before the first removal: a dry run must leave the CLI
    # registrations, settings.json and the plugin cache alone. The two branches
    # of the real path differ - the CLI one deregisters and then only verifies
    # settings.json, while the fallback rewrites it and deletes the cache - so
    # the preview names the branch the host is actually on.
    if command -v "$CLAUDE_BIN" &>/dev/null; then
        echo "DRY-RUN: ${CLAUDE_BIN} plugin uninstall ${PLUGIN_ID}"
        echo "DRY-RUN: ${CLAUDE_BIN} plugin marketplace remove ${MARKETPLACE_NAME}"
        echo "DRY-RUN: verify that ${PLUGIN_ID} and ${MARKETPLACE_NAME} are gone from ${SETTINGS}"
    else
        echo "DRY-RUN: no claude CLI in ${CLAUDE_BIN}: manual fallback only"
        echo "DRY-RUN: rewrite ${SETTINGS} to drop ${PLUGIN_ID} and ${MARKETPLACE_NAME} (needs jq)"
        echo "DRY-RUN: rm -rf ${HOME}/.claude/plugins/cache/${MARKETPLACE_NAME}"
        echo "DRY-RUN: entries that cannot be removed or verified keep settings.json and the cache, and the script exits 1"
    fi
    exit 0
fi

# Both readers return clean, plugin or marketplace. Only duplicate keys
# at the registration boundaries can hide a record. Other sections (hooks,
# permissions, etc.) are unrelated and must not block deregistration.
verify_settings_without_jq() {
    if ! command -v python3 >/dev/null 2>&1; then
        if command -v jq >/dev/null 2>&1; then
            echo "[${COMPONENT}] ERROR: Cannot verify $1. Install cmp (diffutils) to use jq, or install Python 3 and retry." >&2
        else
            echo "[${COMPONENT}] ERROR: Cannot verify $1. Install jq with cmp or Python 3 and retry." >&2
        fi
        return 1
    fi
    python3 -I -S - "$1" "$PLUGIN_ID" "$MARKETPLACE_NAME" "$COMPONENT" <<'PY'
import json
import sys

path, plugin, marketplace, component = sys.argv[1:]


def check_escapes(value):
    # json combines valid pairs. Match jq by rejecting remaining high
    # surrogates, including those in values a duplicate key would hide.
    if isinstance(value, str):
        if any(0xD800 <= ord(ch) <= 0xDBFF for ch in value):
            raise ValueError("unpaired high surrogate escape")
    elif isinstance(value, list):
        for item in value:
            check_escapes(item)
    # Nested objects have already gone through the object_pairs_hook.


class SettingsObject(dict):
    def __init__(self, pairs):
        super().__init__()
        self.duplicates = set()
        for key, value in pairs:
            check_escapes(key)
            check_escapes(value)
            if key in self:
                self.duplicates.add(key)
            self[key] = value


def reject_constant(value):
    raise ValueError("invalid JSON number: " + value)


def registration_state(settings):
    if not isinstance(settings, SettingsObject):
        raise ValueError("expected one settings object")
    state = "clean"
    for field, key, result in (
        ("enabledPlugins", plugin, "plugin"),
        ("extraKnownMarketplaces", marketplace, "marketplace"),
    ):
        if field in settings.duplicates:
            raise ValueError("duplicate key: " + field)
        entries = settings.get(field)
        if entries is None:
            continue
        if not isinstance(entries, SettingsObject):
            raise ValueError("expected an object for " + field)
        if entries.duplicates:
            raise ValueError("duplicate key in " + field)
        if key in entries and state == "clean":
            state = result
    return state


try:
    with open(path, encoding="utf-8-sig") as stream:
        settings = json.load(
            stream, object_pairs_hook=SettingsObject, parse_constant=reject_constant
        )
        print(registration_state(settings))
except (OSError, ValueError, RecursionError) as exc:
    sys.exit("[{}] ERROR: {} could not be parsed or read: {}".format(component, path, exc))
PY
}

settings_state() {
    if ! command -v jq >/dev/null 2>&1 || ! command -v cmp >/dev/null 2>&1; then
        verify_settings_without_jq "$1"
        return
    fi
    # jq silently replaces malformed bytes with U+FFFD. Even a byte count
    # can match (e.g. ED A0 80), so compare the raw round trip before edits.
    if ! jq -Rsj . "$1" | cmp -s - "$1"; then
        echo "[${COMPONENT}] ERROR: $1 could not be parsed or read as UTF-8." >&2
        return 1
    fi
    if ! jq -Rse '
        ltrimstr("\uFEFF")
        # jq normalizes non-JSON numbers. Report the position without
        # copying potentially sensitive settings into the diagnostic.
        | all(match("\"(?:[^\"\\\\]|\\\\.)*\"|[^\\[\\]{}:,\" \t\r\n]+"; "g");
              # jq 1.6 can accept raw control bytes inside strings.
              (.string | (startswith("\"") and all(explode[]; . >= 32))
               or . == "true" or . == "false" or . == "null"
               or test("^-?(0|[1-9][0-9]*)(\\.[0-9]+)?([eE][+-]?[0-9]+)?$"))
              or error("invalid JSON literal at character \(.offset + 1)"))
    ' "$1" >/dev/null; then
        echo "[${COMPONENT}] ERROR: $1 could not be parsed. Expected a valid JSON literal." >&2
        return 1
    fi
    # Normal jq object parsing discards duplicate keys. A stream emits one
    # value event per leaf and an end event for each nonempty container.
    # Strip the last path component of end events to count the container.
    # Consume events with inputs. jq 1.6 and 1.7.1 can split off the last
    # end event with --stream --slurp when the file has no final newline.
    if ! jq --stream -ne '
        [ inputs | if length == 1 then .[0][:-1] else .[0] end
          | select(length <= 2 and (.[0] == "enabledPlugins" or .[0] == "extraKnownMarketplaces"))
        ] as $paths
        | if ($paths | unique | length) != ($paths | length) then
              error("duplicate key in enabledPlugins or extraKnownMarketplaces")
          else true end
    ' "$1" >/dev/null || ! jq -ser --arg id "$PLUGIN_ID" --arg market "$MARKETPLACE_NAME" '
        if length != 1 or (.[0] | type) != "object" then error("expected one settings object")
          else .[0] end
        | if any(.enabledPlugins, .extraKnownMarketplaces; . != null and type != "object") then
              error("expected an object for enabledPlugins and extraKnownMarketplaces")
          elif (.enabledPlugins // {} | has($id)) then "plugin"
          elif (.extraKnownMarketplaces // {} | has($market)) then "marketplace"
          else "clean" end
    ' "$1"; then
        echo "[${COMPONENT}] ERROR: $1 could not be parsed or verified. Check the jq diagnostic above." >&2
        return 1
    fi
}

report_registration() {
    case "$1" in
        plugin) echo "[${COMPONENT}] ERROR: $PLUGIN_ID is still in .enabledPlugins of $SETTINGS." >&2 ;;
        marketplace) echo "[${COMPONENT}] ERROR: $MARKETPLACE_NAME is still in .extraKnownMarketplaces of $SETTINGS." >&2 ;;
        *) echo "[${COMPONENT}] ERROR: Cannot verify registrations in $SETTINGS." >&2 ;;
    esac
}

# Whether the CLI can answer at all. Without settings.json there is no second
# witness, so a CLI that cannot even report its version leaves nothing to confirm
# the removal with — and "cannot confirm" must not be reported as "removed".
claude_cli_usable() {
    "$CLAUDE_BIN" --version >/dev/null 2>&1 && return 0
    "$CLAUDE_BIN" version >/dev/null 2>&1 && return 0
    "$CLAUDE_BIN" --help >/dev/null 2>&1 && return 0
    return 1
}

if command -v "$CLAUDE_BIN" &>/dev/null; then
    "$CLAUDE_BIN" plugin uninstall "$PLUGIN_ID" 2>&1 || true
    "$CLAUDE_BIN" plugin marketplace remove "$MARKETPLACE_NAME" 2>&1 || true
    # Verify rather than trust: both statuses above are swallowed because "was not
    # installed" and "refused" are indistinguishable by exit code alone. The caller
    # deletes the adapter resources as soon as this script returns 0, so a
    # registration that survived would be left pointing at nothing.
    CLI_FAILED=0
    if [ ! -f "$SETTINGS" ] && ! claude_cli_usable; then
        echo "[${COMPONENT}] ERROR: $SETTINGS does not exist and ${CLAUDE_BIN} cannot answer --version," >&2
        echo "[${COMPONENT}] ERROR: so nothing confirms the plugin was removed. Refusing to report success." >&2
        CLI_FAILED=1
    fi
    if [ -f "$SETTINGS" ]; then
        if ! state="$(settings_state "$SETTINGS")"; then
            CLI_FAILED=1
        elif [ "$state" != clean ]; then
            report_registration "$state"
            CLI_FAILED=1
        fi
    fi
    if [ "$CLI_FAILED" = "1" ]; then
        echo "[${COMPONENT}] ${AGENT} plugin removal is incomplete. Resolve the problem above and retry." >&2
        exit 1
    fi
    echo "[${COMPONENT}] ${AGENT} plugin removed via claude CLI."
    exit 0
fi

echo "[${COMPONENT}] claude CLI not found — falling back to manual cleanup."

# Do not rewrite an unrelated settings file. For a live record, validate
# the jq output before replacing the original or touching the plugin cache.
MANUAL_FAILED=0
if [ -f "$SETTINGS" ]; then
    if ! state="$(settings_state "$SETTINGS")"; then
        MANUAL_FAILED=1
    elif [ "$state" != clean ]; then
        if ! command -v jq >/dev/null 2>&1; then
            report_registration "$state"
            echo "[${COMPONENT}] ERROR: jq is unavailable, so manual cleanup cannot rewrite $SETTINGS." >&2
            MANUAL_FAILED=1
        elif [ "$state" != plugin ] && [ "$state" != marketplace ]; then
            report_registration "$state"
            MANUAL_FAILED=1
        elif ! tmp="$(mktemp "${SETTINGS}.XXXXXX")"; then
            echo "[${COMPONENT}] ERROR: Cannot create a temporary file beside $SETTINGS." >&2
            MANUAL_FAILED=1
        else
            if jq -e --arg id "$PLUGIN_ID" --arg mkt "$MARKETPLACE_NAME" '
                if .enabledPlugins then .enabledPlugins |= del(.[$id]) else . end
                | if .extraKnownMarketplaces then .extraKnownMarketplaces |= del(.[$mkt]) else . end
            ' "$SETTINGS" > "$tmp" &&
                verified="$(settings_state "$tmp")" && [ "$verified" = clean ] &&
                mv "$tmp" "$SETTINGS"; then
                echo "[${COMPONENT}] cleaned $SETTINGS"
            else
                rm -f "$tmp" 2>/dev/null || true
                echo "[${COMPONENT}] ERROR: $SETTINGS could not be rewritten and verified." >&2
                MANUAL_FAILED=1
            fi
        fi
    fi
fi
# Decided *before* the cache is removed. The plugin cache is one of the resources
# the registration points at, so deleting it and then reporting "resources were
# left in place" was a lie: the retry this message promises would have found the
# settings entry still enabling a plugin whose files were already gone.
if [ "$MANUAL_FAILED" = "1" ]; then
    echo "[${COMPONENT}] ${AGENT} plugin removal is incomplete; settings and the plugin cache" >&2
    echo "[${COMPONENT}] were both left in place so this can be retried." >&2
    echo "[${COMPONENT}] Resolve the settings error or restore the Claude CLI before retrying." >&2
    exit 1
fi
rm -rf "$HOME/.claude/plugins/cache/${MARKETPLACE_NAME}" 2>/dev/null || true
echo "[${COMPONENT}] manual cleanup complete."
