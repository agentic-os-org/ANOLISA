#!/usr/bin/env bash
# Regression tests for the claude-code adapter's ANOLISA_DRY_RUN previews.
#
# The adapter drives the official `claude plugin` CLI and, when the plugin
# manifest has not been stamped yet, writes it into the plugin tree itself; its
# uninstall additionally rewrites settings.json and deletes the plugin cache in
# the no-CLI fallback. The two uninstall branches differ, so the preview has to
# name the one the host is on.
set -uo pipefail

PASS=0
FAIL=0
pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-claude-code-test.XXXXXX)"
trap 'rm -rf "$SANDBOX"' EXIT

FAKE_HOME="$SANDBOX/home"
ADAPTER_DIR="$SANDBOX/adapter root"
mkdir -p "$FAKE_HOME/.claude" "$ADAPTER_DIR" "$SANDBOX/bin"
cp -R "$SOURCE_ADAPTER_DIR"/. "$ADAPTER_DIR"/

INSTALL_SH="$ADAPTER_DIR/claude-code/scripts/install.sh"
UNINSTALL_SH="$ADAPTER_DIR/claude-code/scripts/uninstall.sh"
PLUGIN_SRC="$ADAPTER_DIR/claude-code"
MANIFEST="$PLUGIN_SRC/.claude-plugin/plugin.json"
TEMPLATE="$PLUGIN_SRC/.claude-plugin/plugin.json.in"
SETTINGS="$FAKE_HOME/.claude/settings.json"
CACHE="$FAKE_HOME/.claude/plugins/cache/anolisa-tokenless"
STUB_LOG="$FAKE_HOME/.claude-stub.log"

# The manifest is a generated file; drop the stamped copy so the first dry run
# meets the dev-fallback path the preview has to describe.
rm -f "$MANIFEST"

# A `claude` stand-in: it logs every invocation, answers the version probes and
# the marketplace listing (empty by default), and drops a
# cache marker on `plugin install`.
CLAUDE_STUB="$SANDBOX/bin/claude"
cat > "$CLAUDE_STUB" <<'STUBEOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$HOME/.claude-stub.log"
case "$*" in
    --version|version|--help) echo "1.0.0 (Claude Code)"; exit 0 ;;
    "plugin marketplace list")
        case "${TEST_MARKETPLACE_LIST:-}" in
            large)
                echo "anolisa-tokenless local"
                exec awk 'BEGIN { for (i = 0; i < 200000; i++) print "other", i }' ;;
            failed) echo "anolisa-tokenless local"; exit 1 ;;
        esac
        exit 0 ;;
    "plugin install"*) mkdir -p "$HOME/.claude/plugins/cache/anolisa-tokenless"; exit 0 ;;
    *) exit 0 ;;
esac
STUBEOF
chmod +x "$CLAUDE_STUB"

# Verification should ignore unrelated entries with either JSON reader.
cat > "$SETTINGS" <<'JSONEOF'
{
  "enabledPlugins": {"foreign@local": true},
  "hooks": {"PreToolUse": [{"hooks": [{"command": "keep-me"}]}]}
}
JSONEOF
settings_before="$(cksum "$SETTINGS")"

# The flag under test must be the only one in play: a shell that exported
# ANOLISA_DRY_RUN would silently turn the "real" runs below into dry runs.
env_for() {
    env -u ANOLISA_DRY_RUN -u ANOLISA_TARGET -u ANOLISA_COMPONENT \
        -u TOKENLESS_VERSION -u ANOLISA_VERSION \
        HOME="$FAKE_HOME" CLAUDE_BIN="$CLAUDE_STUB" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" "$@"
}
calls() {
    local n
    n="$(grep -Fc -- "$1" "$STUB_LOG" 2>/dev/null)"
    echo "${n:-0}"
}
snapshot() { cat "$STUB_LOG" 2>/dev/null || true; }
log_size() { wc -c < "$STUB_LOG" 2>/dev/null || echo 0; }
expect_line() {  # <label> <expected line> <output>
    case "$3" in
        *"$2"*) pass "$1" ;;
        *) fail "$1 (missing: $2)" ;;
    esac
}
expect_no_line() {  # <label> <unexpected line> <output>
    if printf '%s\n' "$3" | grep -Fq -- "$2"; then
        fail "$1 (unexpected: $2)"
    else
        pass "$1"
    fi
}

# ── A dry-run install previews and writes nothing ───────────────────────────
dry_install_out="$(env_for env ANOLISA_DRY_RUN=1 bash "$INSTALL_SH" 2>&1)"
expect_line "dry-run install previews the dev-fallback stamp" \
    "DRY-RUN: stamp $MANIFEST from $TEMPLATE" "$dry_install_out"
expect_line "dry-run install previews the qualified marketplace add" \
    "DRY-RUN: $CLAUDE_STUB plugin marketplace add $PLUGIN_SRC (only when the marketplace is not registered)" "$dry_install_out"
expect_line "dry-run install previews the plugin install" \
    "DRY-RUN: $CLAUDE_STUB plugin install tokenless@anolisa-tokenless" "$dry_install_out"
if [ ! -f "$MANIFEST" ] && [ ! -e "$STUB_LOG" ]; then
    pass "dry-run install leaves the plugin tree and the CLI alone"
else
    fail "dry-run install stamped the manifest or called the CLI"
fi

# ── The real install still stamps the manifest and drives the CLI ───────────
if env_for bash "$INSTALL_SH" >/dev/null 2>&1; then
    pass "install succeeds"
else
    fail "install failed"
fi
if [ -f "$MANIFEST" ]; then
    pass "install stamps the plugin manifest"
else
    fail "install did not stamp the manifest"
fi
if [ "$(calls 'plugin marketplace add')" -eq 1 ] && \
        [ "$(calls 'plugin install tokenless@anolisa-tokenless')" -ge 1 ]; then
    pass "install registers the marketplace and the plugin through the CLI"
else
    fail "install did not register with the CLI"
fi
if [ "$(log_size)" -gt 0 ]; then
    pass "the CLI log is a usable snapshot"
else
    fail "the CLI log is empty, so the snapshots below prove nothing"
fi

# A match on the first line must survive a listing larger than a pipe buffer.
: > "$STUB_LOG"
if env_for env TEST_MARKETPLACE_LIST=large bash "$INSTALL_SH" >/dev/null 2>&1 &&
        [ "$(calls 'plugin marketplace add')" -eq 0 ] &&
        [ "$(calls 'plugin install tokenless@anolisa-tokenless')" -eq 1 ]; then
    pass "a long listing skips duplicate marketplace registration"
else
    fail "a long listing lost the registered marketplace"
fi
: > "$STUB_LOG"
if env_for env TEST_MARKETPLACE_LIST=failed bash "$INSTALL_SH" >/dev/null 2>&1 &&
        [ "$(calls 'plugin marketplace add')" -eq 1 ]; then
    pass "partial output from a failed listing does not suppress registration"
else
    fail "trusted a failed marketplace listing"
fi

# ── An already-stamped host does not get a stamp preview ────────────────────
stamped_out="$(env_for env ANOLISA_DRY_RUN=1 bash "$INSTALL_SH" 2>&1)"
expect_no_line "an already-stamped host is not told the manifest would be stamped" \
    "DRY-RUN: stamp $MANIFEST" "$stamped_out"
expect_line "an already-stamped host still gets the registration preview" \
    "DRY-RUN: $CLAUDE_STUB plugin install tokenless@anolisa-tokenless" "$stamped_out"

# ── A dry-run uninstall previews and removes nothing ────────────────────────
calls_before="$(snapshot)"
dry_uninstall_out="$(env_for env ANOLISA_DRY_RUN=1 bash "$UNINSTALL_SH" 2>&1)"
expect_line "dry-run uninstall previews the plugin removal" \
    "DRY-RUN: $CLAUDE_STUB plugin uninstall tokenless@anolisa-tokenless" "$dry_uninstall_out"
expect_line "dry-run uninstall previews the marketplace removal" \
    "DRY-RUN: $CLAUDE_STUB plugin marketplace remove anolisa-tokenless" "$dry_uninstall_out"
expect_line "dry-run uninstall previews the settings verification" \
    "DRY-RUN: verify that tokenless@anolisa-tokenless and anolisa-tokenless are gone from $SETTINGS" "$dry_uninstall_out"
expect_no_line "a dry run with the CLI in place does not claim the cache is deleted" \
    "rm -rf $CACHE" "$dry_uninstall_out"
if [ -d "$CACHE" ] && [ "$(cksum "$SETTINGS")" = "$settings_before" ] && \
        [ "$(snapshot)" = "$calls_before" ]; then
    pass "dry-run uninstall leaves the cache, settings.json and the CLI alone"
else
    fail "dry-run uninstall removed host state"
fi

# ── Without a resolvable CLI the preview names the fallback instead ─────────
no_cli_out="$(env_for env ANOLISA_DRY_RUN=1 CLAUDE_BIN="$SANDBOX/bin/missing-claude" \
    bash "$UNINSTALL_SH" 2>&1)"
expect_line "a no-CLI dry run previews the manual fallback" \
    "DRY-RUN: no claude CLI in $SANDBOX/bin/missing-claude: manual fallback only" "$no_cli_out"
expect_line "the fallback preview names the settings rewrite" \
    "DRY-RUN: rewrite $SETTINGS to drop tokenless@anolisa-tokenless and anolisa-tokenless (needs jq)" "$no_cli_out"
expect_line "the fallback preview names the cache removal" \
    "DRY-RUN: rm -rf $CACHE" "$no_cli_out"
expect_no_line "a no-CLI dry run does not announce CLI calls it cannot make" \
    "plugin uninstall tokenless@anolisa-tokenless" "$no_cli_out"

# ── The real uninstall still drives the CLI and stays idempotent ────────────
if env_for bash "$UNINSTALL_SH" >/dev/null 2>&1; then
    pass "uninstall succeeds"
else
    fail "uninstall failed"
fi
if [ "$(calls 'plugin uninstall tokenless@anolisa-tokenless')" -ge 1 ] && \
        [ "$(calls 'plugin marketplace remove anolisa-tokenless')" -ge 1 ]; then
    pass "uninstall deregisters the plugin and the marketplace"
else
    fail "uninstall did not deregister with the CLI"
fi
# The CLI path leaves the cache to the CLI (only the no-CLI fallback removes
# it), so the second uninstall must simply stay idempotent.
if env_for bash "$UNINSTALL_SH" >/dev/null 2>&1; then
    pass "repeated uninstall is idempotent"
else
    fail "repeated uninstall failed"
fi

# The adapter prepends /usr/local/bin. Mask discovery even on hosts that
# have jq there, without changing or replacing the installed tools.
run_reader() {
    env_for env CLAUDE_BIN="$2" bash -c '
        command() {
            if [[ "$1" == -v && (
                    ( "$reader" == no-cmp && "$2" == cmp ) ||
                    ( "$reader" == jq-only && ( "$2" == cmp || "$2" == python3 ) ) ||
                    ( "$reader" == python3 && "$2" == jq ) ||
                    ( "$reader" == none && ( "$2" == jq || "$2" == python3 ) )
            ) ]]; then
                return 1
            fi
            builtin command "$@"
        }
        reader="$2"
        source "$1"
    ' test-uninstall "$UNINSTALL_SH" "$1" 2>&1
}

missing="$SANDBOX/bin/missing-claude"
printf '%s\n' '{"description":"tokenless@anolisa-tokenless","enabledPlugins":{"other":true}}' > "$SETTINGS"
unrelated_before="$(cksum "$SETTINGS")"
if ! run_reader none "$missing" >/dev/null && [ -d "$CACHE" ]; then
    pass "missing both readers preserves the cache"
else
    fail "cleanup proceeded without a JSON reader"
fi
if ! command -v python3 >/dev/null 2>&1; then
    fail "Python 3 is required to exercise the no-jq reader"
elif run_reader python3 "$missing" >/dev/null && [ ! -d "$CACHE" ] &&
        [ "$(cksum "$SETTINGS")" = "$unrelated_before" ]; then
    pass "retry ignores unrelated text and preserves the settings bytes"
else
    fail "unrelated text blocked cleanup or settings changed"
fi

# Neither a refusing CLI nor manual cleanup should accept a broken store.
check_invalid() {
    printf '%s' "$1" > "$SETTINGS"
    check_invalid_file "$2"
}
check_invalid_file() {
    local reason="$1" before output
    mkdir -p "$CACHE"
    printf 'keep\n' > "$CACHE/marker"
    before="$(cksum "$SETTINGS")"
    if output="$(run_reader "$reader" "$cli")" || [[ ! -f "$CACHE/marker" ]] ||
            [[ "$(cksum "$SETTINGS")" != "$before" ]]; then
        fail "$reader $cli accepted or changed invalid input (expected $reason)"
    else
        expect_line "$reader $cli diagnoses $reason" "$reason" "$output"
    fi
}
for reader in python3 jq; do
    command -v "$reader" >/dev/null 2>&1 || continue
    for cli in "$CLAUDE_STUB" /bin/false "$missing"; do
        check_invalid "" "could not be parsed"
        check_invalid "   " "could not be parsed"
        check_invalid '{"enabledPlugins":' "could not be parsed"
        check_invalid $'{"note":"\xff\xfe"}' "could not be parsed"
        check_invalid $'{"note":"\xe2\x82"}' "could not be parsed"
        check_invalid $'{"note":"\xed\xa0\x80"}' "could not be parsed"
        # Write NUL directly because Bash variables cannot hold it.
        printf '{"note":"he\000llo"}' > "$SETTINGS"
        check_invalid_file "could not be parsed"
        printf '{"enabledPlugins":{"a\000b":true},"extraKnownMarketplaces":{"anolisa-tokenless":{}}}' > "$SETTINGS"
        check_invalid_file "could not be parsed"
        check_invalid $'{"note":"he\x1fllo"}' "could not be parsed"
        check_invalid '{"note":"\ud800"}' "could not be parsed"
        check_invalid '{"items":[["\udc00\ud800"]]}' "could not be parsed"
        check_invalid '{"\udbff":true}' "could not be parsed"
        check_invalid '{"note":"\ud800","note":"ok"}' "could not be parsed"
        printf '%s' '{"note":"\u0000\u001f\t\ud83d\ude00\udc00\\ud800"}' > "$SETTINGS"
        if run_reader "$reader" "$cli" >/dev/null; then
            pass "$reader accepts escaped controls, a pair, a low surrogate and literal escape text"
        else
            fail "$reader rejected supported JSON escapes"
        fi
        # A real replacement character is valid, including after a UTF-8 BOM.
        printf '\xef\xbb\xbf{"note":"中文 \xef\xbf\xbd"}' > "$SETTINGS"
        utf8_before="$(cksum "$SETTINGS")"
        if run_reader "$reader" "$cli" >/dev/null && [ "$(cksum "$SETTINGS")" = "$utf8_before" ]; then
            pass "$reader preserves valid multibyte text, BOM and U+FFFD"
        else
            fail "$reader rejected or rewrote valid UTF-8"
        fi
        check_invalid '{"theme":NaN}' "could not be parsed"
        check_invalid '{"theme":01}' "could not be parsed"
        check_invalid '{"nested":[Infinity]}' "could not be parsed"
        check_invalid '{"nested":[-Infinity]}' "could not be parsed"
        check_invalid '{"nested":[1.]}' "could not be parsed"
        check_invalid '{"nested":[.5]}' "could not be parsed"
        check_invalid '{"nested":[+1]}' "could not be parsed"
        check_invalid '{"enabledPlugins":[]}' "expected an object"
        check_invalid '{"extraKnownMarketplaces":"wrong"}' "expected an object"
        check_invalid '{"enabledPlugins":{"tokenless@anolisa-tokenless":true},"enabledPlugins":{}}' "duplicate key"
        check_invalid '{"extraKnownMarketplaces":{"a":{"x":1},"a":{}}}' "duplicate key"
        # Keep the final key short and omit the newline to exercise jq 1.6/1.7 stream handling.
        printf '%s' '{"numbers":[0,-0,1.25,-2e+3,4.5E-6],"msg":"NaN \"01\" \\Infinity"}' > "$SETTINGS"
        numbers_before="$(cksum "$SETTINGS")"
        if run_reader "$reader" "$cli" >/dev/null && [ "$(cksum "$SETTINGS")" = "$numbers_before" ]; then
            pass "$reader accepts JSON numbers and ignores number-like text in strings"
        else
            fail "$reader rejected or rewrote valid numbers or quoted text"
        fi
        printf '%s' '{"theme":"dark"}' > "$SETTINGS"
        if run_reader "$reader" "$cli" >/dev/null && [ "$(cat "$SETTINGS")" = '{"theme":"dark"}' ]; then
            pass "$reader accepts an unrelated final string without a trailing newline"
        else
            fail "$reader rejected or rewrote a clean settings object"
        fi
        printf '%s\n' '{"enabledPlugins":{},"hooks":{"PreToolUse":[{"a":1,"a":2}]}}' > "$SETTINGS"
        hooks_before="$(cksum "$SETTINGS")"
        if run_reader "$reader" "$cli" >/dev/null &&
                [[ "$(cksum "$SETTINGS")" == "$hooks_before" ]]; then
            pass "$reader ignores unrelated duplicate hook keys"
        else
            fail "$reader blocked or rewrote unrelated hooks"
        fi
    done
done
if command -v jq >/dev/null 2>&1; then
    reader=jq-only
    cli="$missing"
    check_invalid '{}' "Install cmp"
    reader=no-cmp
    cli="$missing"
    check_invalid $'{"note":"\xed\xa0\x80"}' "could not be parsed"
    printf '%s\n' '{}' > "$SETTINGS"
    if run_reader no-cmp "$missing" >/dev/null && [[ ! -d "$CACHE" ]]; then
        pass "Python verifies clean settings when cmp is missing"
    else
        fail "missing cmp prevented the Python fallback"
    fi
    reader=jq
    check_invalid '{"theme":NaN}' "invalid JSON literal at character 10"
    mkdir -p "$CACHE"
    printf '%s\n' '{"enabledPlugins":{"tokenless@anolisa\u002dtokenless":true,"other":true},"extraKnownMarketplaces":{"anolisa-tokenless":{"source":{"path":"local"}}}}' > "$SETTINGS"
    before="$(cksum "$SETTINGS")"
    if output="$(env_for env CLAUDE_BIN="$missing" bash -c '
        mktemp() { return 1; }
        source "$1"
    ' test-mktemp "$UNINSTALL_SH" 2>&1)" || [[ ! -d "$CACHE" ]] ||
            [[ "$(cksum "$SETTINGS")" != "$before" ]]; then
        fail "temporary file failure did not preserve settings and cache"
    else
        expect_line "temporary file failure explains the retry" \
            "[tokenless] ERROR: Cannot create a temporary file" "$output"
    fi
    if run_reader jq "$missing" >/dev/null && [[ ! -d "$CACHE" ]] &&
            jq -e '.enabledPlugins == {"other":true} and .extraKnownMarketplaces == {}' "$SETTINGS" >/dev/null; then
        pass "manual rewrite removes decoded registrations and preserves other plugins"
    else
        fail "manual rewrite did not leave a verified clean registration"
    fi
fi

echo ""
echo "Claude Code adapter tests: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
