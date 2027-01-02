#!/usr/bin/env bash
# Regression tests for the Codex adapter's ANOLISA_DRY_RUN previews.
#
# The adapter is the only one of the tokenless family whose install and
# uninstall did the full job whatever ANOLISA_DRY_RUN said. Its install has two
# write paths a preview must cover - the dev fallback that builds and installs
# the component binary when the host has none, and the marketplace tree plus the
# two `codex plugin` registrations - and its uninstall decides between two
# branches by whether a CLI can be resolved at all.
#
# The suite must not depend on the host: `PATH` is scrubbed, and the adapter's
# own absolute-path probes (/usr/local/bin/tokenless, /usr/bin/tokenless) are
# resolved the same way install.sh resolves them so a developer machine that has
# tokenless installed behaves like a clean CI runner.
set -uo pipefail

PASS=0
FAIL=0
SKIP=0
pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }
skip() { echo "[SKIP] $1"; SKIP=$((SKIP + 1)); }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-codex-install-test.XXXXXX)"
trap 'rm -rf "$SANDBOX"' EXIT

FAKE_HOME="$SANDBOX/home"
PREFIX="$SANDBOX/prefix"
XDG="$SANDBOX/xdg"
CODEX_HOME_DIR="$SANDBOX/codex-home"
mkdir -p "$FAKE_HOME" "$PREFIX/bin" "$SANDBOX/bin" "$XDG" "$CODEX_HOME_DIR"

INSTALL_SH="$ADAPTER_DIR/codex/scripts/install.sh"
UNINSTALL_SH="$ADAPTER_DIR/codex/scripts/uninstall.sh"
MARKETPLACE_DIR="$XDG/anolisa/codex-marketplace"
AGENTS_DIR="$MARKETPLACE_DIR/.agents/plugins"
PLUGIN_LINK="$MARKETPLACE_DIR/tokenless"
PLUGIN_SRC="$(cd "$ADAPTER_DIR/codex" && pwd)"
# install.sh resolves its source tree as `dirname(script)/../../../..`, which
# is the tokenless crate root in this checkout.
SRCDIR_EXPECTED="$(cd "$(dirname "$INSTALL_SH")/../../../.." && pwd)"
STUB_LOG="$FAKE_HOME/.codex-stub.log"
TOKENLESS_BIN="$PREFIX/bin/tokenless"
CONFIG_TOML="$CODEX_HOME_DIR/config.toml"

write_tokenless_stub() {
    cat > "$TOKENLESS_BIN" <<'STUBEOF'
#!/usr/bin/env bash
[ "${1:-}" = "--version" ] && echo "tokenless 0.0.0-test"
exit 0
STUBEOF
    chmod +x "$TOKENLESS_BIN"
}

# install.sh walks `command -v tokenless` (under the scrubbed PATH below), then
# `$BINDIR/tokenless` - the sandbox stub - and only then /usr/local/bin and
# /usr/bin. Ask the same question instead of recomputing that list, so the
# expectation cannot drift from the resolution the adapter performs.
EFFECTIVE_BIN="$(env -i PATH="$SANDBOX/bin:/usr/bin:/bin" bash -c 'command -v tokenless' || true)"
[ -n "$EFFECTIVE_BIN" ] || EFFECTIVE_BIN="$TOKENLESS_BIN"

# HOST_BIN only decides whether the no-binary scenario can run at all: that is
# the context where the stub has been moved away and an absolute fallback wins.
HOST_BIN=""
for candidate in /usr/local/bin/tokenless /usr/bin/tokenless; do
    if [ -x "$candidate" ]; then
        HOST_BIN="$candidate"
        break
    fi
done

write_tokenless_stub

# The codex CLI stand-in logs every call and defaults to an empty inventory.
CODEX_STUB="$SANDBOX/bin/codex"
cat > "$CODEX_STUB" <<'STUBEOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$HOME/.codex-stub.log"
if [[ "$*" == "plugin marketplace list" ]]; then
    case "${TEST_MARKETPLACE_LIST:-}" in
        large)
            echo "anolisa-tokenless local"
            exec awk 'BEGIN { for (i = 0; i < 200000; i++) print "other", i }' ;;
        failed) echo "anolisa-tokenless local"; exit 1 ;;
    esac
fi
exit 0
STUBEOF
chmod +x "$CODEX_STUB"

# A `cargo` stand-in that records every invocation: "no build happened" is then
# proven by an empty log rather than by a file name nothing ever creates.
CARGO_LOG="$SANDBOX/cargo.log"
cat > "$SANDBOX/bin/cargo" <<STUBEOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$CARGO_LOG"
exit 0
STUBEOF
chmod +x "$SANDBOX/bin/cargo"

# `env -i` keeps the host out of the picture: the flag under test must be the
# only one in play, and `command -v tokenless` must not find a product installed
# on the developer machine.
env_for() {
    env -i PATH="$SANDBOX/bin:/usr/bin:/bin" HOME="$FAKE_HOME" \
        TOKENLESS_INSTALL_PREFIX="$PREFIX" XDG_DATA_HOME="$XDG" \
        CODEX_HOME="$CODEX_HOME_DIR" CODEX_BIN="$CODEX_STUB" \
        CARGO_LOG="$CARGO_LOG" "$@"
}
calls() {
    local n
    n="$(grep -Fc -- "$1" "$STUB_LOG" 2>/dev/null)"
    echo "${n:-0}"
}
snapshot_log() { cat "$STUB_LOG" 2>/dev/null || true; }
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

# ── A dry-run install with the binary in place previews and writes nothing ──
dry_install_out="$(env_for env ANOLISA_DRY_RUN=1 bash "$INSTALL_SH" 2>&1)"
expect_line "dry-run install keeps the resolved binary" \
    "DRY-RUN: keep the existing tokenless binary $EFFECTIVE_BIN" "$dry_install_out"
expect_line "dry-run install previews the marketplace tree" \
    "DRY-RUN: mkdir -p $AGENTS_DIR" "$dry_install_out"
expect_line "dry-run install previews the plugin symlink" \
    "DRY-RUN: ln -s $PLUGIN_SRC $PLUGIN_LINK" "$dry_install_out"
expect_line "dry-run install previews the manifest write" \
    "DRY-RUN: write $AGENTS_DIR/marketplace.json" "$dry_install_out"
expect_line "dry-run install previews the manifest ownership record" \
    "hard link at $AGENTS_DIR/.tokenless-manifest" "$dry_install_out"
expect_line "dry-run install previews the conditional marketplace removal" \
    "DRY-RUN: $CODEX_STUB plugin marketplace remove anolisa-tokenless (only when it is already registered)" "$dry_install_out"
expect_line "dry-run install previews the marketplace registration" \
    "DRY-RUN: $CODEX_STUB plugin marketplace add $MARKETPLACE_DIR" "$dry_install_out"
expect_line "dry-run install previews the plugin registration" \
    "DRY-RUN: $CODEX_STUB plugin add tokenless@anolisa-tokenless" "$dry_install_out"
if [ ! -e "$MARKETPLACE_DIR" ] && [ ! -e "$STUB_LOG" ]; then
    pass "dry-run install leaves the marketplace tree, the manifest and the CLI alone"
else
    fail "dry-run install wrote to the host"
fi

# ── A dry-run install without the binary previews the build it would run ────
if [ -n "$HOST_BIN" ]; then
    skip "host has $HOST_BIN, so the no-binary preview cannot be exercised here"
else
    mv "$TOKENLESS_BIN" "$SANDBOX/tokenless.saved"
    no_binary_out="$(env_for env ANOLISA_DRY_RUN=1 bash "$INSTALL_SH" 2>&1)"
    mv "$SANDBOX/tokenless.saved" "$TOKENLESS_BIN"
    expect_line "dry-run install previews the source build" \
        "DRY-RUN: cargo build --release -p tokenless-cli in $SRCDIR_EXPECTED" "$no_binary_out"
    expect_line "dry-run install previews the built binary install" \
        "DRY-RUN: install the built binary to $TOKENLESS_BIN (mode 755)" "$no_binary_out"
    if [ ! -e "$MARKETPLACE_DIR" ] && [ ! -e "$STUB_LOG" ] \
            && [ ! -s "$CARGO_LOG" ]; then
        pass "a host without the binary is not built on in a dry run"
    else
        fail "the dry run built or installed the component binary"
    fi

    # …and without a source tree the real run refuses at Phase 1, so the dry run
    # must refuse at the same point, with the same message and the same exit
    # code — not preview Phase 2 writes a real run never reaches.
    mv "$TOKENLESS_BIN" "$SANDBOX/tokenless.saved"
    empty_source="$SANDBOX/empty-source"
    mkdir -p "$empty_source"
    no_source_rc=0
    no_source_out="$(env_for env ANOLISA_DRY_RUN=1 TOKENLESS_SOURCE_DIR="$empty_source" bash "$INSTALL_SH" 2>&1)" || no_source_rc=$?
    mv "$SANDBOX/tokenless.saved" "$TOKENLESS_BIN"
    if [ "$no_source_rc" = 1 ]; then
        pass "a dry run without a source tree exits like the real run"
    else
        fail "a dry run without a source tree: expected exit 1, got $no_source_rc"
    fi
    expect_line "a dry run without a source tree reports the refusal" "ERROR: tokenless binary not found and no source tree at $empty_source" "$no_source_out"
    expect_no_line "a dry run without a source tree emits no preview" "DRY-RUN:" "$no_source_out"
    if [ ! -e "$MARKETPLACE_DIR" ]; then
        pass "a refused dry run creates no marketplace tree"
    else
        fail "a refused dry run created the marketplace tree"
    fi
fi

# ── A dry run without the codex CLI names no work it cannot reach ───────────
no_codex_out="$(env_for env ANOLISA_DRY_RUN=1 CODEX_BIN="$SANDBOX/bin/missing-codex" \
    bash "$INSTALL_SH" 2>&1)"
expect_line "a dry run without the codex CLI reports the skipped registration" \
    "DRY-RUN: no codex CLI found, so the registration and the marketplace directory are both skipped" "$no_codex_out"
expect_no_line "a dry run without the codex CLI does not preview the marketplace tree" \
    "mkdir -p $AGENTS_DIR" "$no_codex_out"

# ── The real install still builds the layout and drives the CLI ─────────────
if env_for bash "$INSTALL_SH" >/dev/null 2>&1; then
    pass "install succeeds"
else
    fail "install failed"
fi
if [ -L "$PLUGIN_LINK" ] && [ "$(readlink "$PLUGIN_LINK")" = "$PLUGIN_SRC" ] && \
        [ -f "$AGENTS_DIR/marketplace.json" ]; then
    pass "install links the plugin in and writes the marketplace manifest"
else
    fail "install did not create the marketplace layout"
fi
if [ "$(calls 'plugin marketplace add')" -eq 1 ] && \
        [ "$(calls 'plugin marketplace remove')" -eq 0 ] && \
        [ "$(calls 'plugin add tokenless@anolisa-tokenless')" -ge 1 ]; then
    pass "install registers the marketplace and the plugin through the CLI"
else
    fail "install did not register with the CLI"
fi
if [ "$(log_size)" -gt 0 ]; then
    pass "the CLI log is a usable snapshot"
else
    fail "the CLI log is empty, so the snapshots below prove nothing"
fi

# ── A dry-run uninstall previews and removes nothing ────────────────────────
calls_before="$(snapshot_log)"
dry_uninstall_out="$(env_for env ANOLISA_DRY_RUN=1 bash "$UNINSTALL_SH" --non-interactive 2>&1)"
expect_line "dry-run uninstall previews the plugin removal" \
    "DRY-RUN: $CODEX_STUB plugin remove tokenless@anolisa-tokenless (only when it is registered)" "$dry_uninstall_out"
expect_line "dry-run uninstall previews the marketplace removal" \
    "DRY-RUN: $CODEX_STUB plugin marketplace remove anolisa-tokenless (only when it is registered)" "$dry_uninstall_out"
expect_line "dry-run uninstall previews the marketplace directory removal" \
    "DRY-RUN: remove only matching Tokenless files from $MARKETPLACE_DIR after deregistration" "$dry_uninstall_out"
expect_line "dry-run uninstall previews the binary removal" \
    "DRY-RUN: rm -f $TOKENLESS_BIN (only when it is there; interactive mode asks first; without a terminal it is kept)" "$dry_uninstall_out"
if [ -L "$PLUGIN_LINK" ] && [ -f "$TOKENLESS_BIN" ] && \
        [ "$(snapshot_log)" = "$calls_before" ]; then
    pass "dry-run uninstall leaves the marketplace, the binary and the CLI alone"
else
    fail "dry-run uninstall removed host state"
fi

# ── A deregister-only dry run previews no binary removal ────────────────────
deregister_out="$(env_for env ANOLISA_DRY_RUN=1 TOKENLESS_DEREGISTER_ONLY=1 \
    bash "$UNINSTALL_SH" --non-interactive 2>&1)"
expect_no_line "a deregister-only dry run leaves the component binary out of the preview" \
    "rm -f $TOKENLESS_BIN" "$deregister_out"

# ── No CLI: the preview follows the config.toml state the real path reads ───
# A config.toml that still names tokenless keeps everything and exits 1.
cat > "$CONFIG_TOML" <<'TOMLEOF'
[plugins."tokenless@anolisa-tokenless"]
enabled = true
TOMLEOF
mentioned_out="$(env_for env ANOLISA_DRY_RUN=1 CODEX_BIN="$SANDBOX/bin/missing-codex" \
    bash "$UNINSTALL_SH" --non-interactive 2>&1)"
expect_line "a no-CLI dry run with config.toml naming tokenless keeps the tree" \
    "DRY-RUN: no codex CLI resolved and $CONFIG_TOML still names tokenless, so the real run keeps" "$mentioned_out"
# ...but the component binary is a separate decision in the real path, which
# removes it whenever TOKENLESS_DEREGISTER_ONLY is unset.
expect_line "that preview still announces the binary removal" \
    "DRY-RUN: rm -f $TOKENLESS_BIN (only when it is there; interactive mode asks first; without a terminal it is kept)" "$mentioned_out"
expect_no_line "that preview does not announce the directory removal" \
    "remove only matching Tokenless files" "$mentioned_out"
if [ -L "$PLUGIN_LINK" ]; then
    pass "the dry run kept the marketplace tree it said it would keep"
else
    fail "the dry run removed the marketplace tree"
fi
# The real run in the same state: directory kept, binary gone, exit 1 - the
# contract tests/test-install-script.sh pins for this shape.
real_run_out="$(env_for env CODEX_BIN="$SANDBOX/bin/missing-codex" \
        bash "$UNINSTALL_SH" --non-interactive 2>&1)"
real_run_rc=$?
# The exit code is the predicate; the output is kept for the failure message.
if [ "$real_run_rc" -eq 0 ]; then
    fail "an unconfirmable registration must exit 1: ${real_run_out}"
elif [ -L "$PLUGIN_LINK" ] && [ ! -e "$TOKENLESS_BIN" ]; then
    pass "the real run keeps the marketplace directory and still removes the binary"
else
    fail "the real run did not mirror its preview (link=$([ -L "$PLUGIN_LINK" ] && echo present || echo gone), binary=$([ -e "$TOKENLESS_BIN" ] && echo present || echo gone)): ${real_run_out}"
fi
# Restore the stub binary for the scenarios below.
write_tokenless_stub

# Without a record the real path can clean up matching files.
rm -f "$CONFIG_TOML"
clean_out="$(env_for env ANOLISA_DRY_RUN=1 CODEX_BIN="$SANDBOX/bin/missing-codex" \
    bash "$UNINSTALL_SH" --non-interactive 2>&1)"
expect_line "a no-CLI dry run without a record announces the directory removal" \
    "DRY-RUN: remove only matching Tokenless files from $MARKETPLACE_DIR" "$clean_out"
expect_line "that preview announces the binary removal as well" \
    "DRY-RUN: rm -f $TOKENLESS_BIN (only when it is there; interactive mode asks first; without a terminal it is kept)" "$clean_out"
if [ -L "$PLUGIN_LINK" ] && [ -f "$TOKENLESS_BIN" ]; then
    pass "the announcing dry run still removed nothing"
else
    fail "the dry run removed host state it only previewed"
fi

# ── The real uninstall still removes both ──────────────────────────────────
if env_for bash "$UNINSTALL_SH" --non-interactive >/dev/null 2>&1; then
    pass "uninstall succeeds"
else
    fail "uninstall failed"
fi
if [ ! -e "$MARKETPLACE_DIR" ] && [ ! -e "$TOKENLESS_BIN" ]; then
    pass "uninstall removes the marketplace directory and the component binary"
else
    fail "uninstall left the marketplace directory or the binary behind"
fi

# ── detect.sh publishes the adapter status next to the binary state ──────
# The exit code stays 0 either way (fail-open - plugin activation is controlled
# by capabilities), so `tokenless init` reads the published `status` instead.
# This detector probes the tokenless binary and never asks codex whether the
# plugin is registered, so it must never claim `ready`.
DETECT_SH="$ADAPTER_DIR/codex/scripts/detect.sh"
detect_env() {  # <PATH> -> detect.sh stdout, host scrubbed out
    env -i PATH="$1" HOME="$FAKE_HOME" XDG_DATA_HOME="$XDG" \
        ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" ANOLISA_COMPONENT=tokenless \
        ANOLISA_TARGET=codex bash "$DETECT_SH" 2>/dev/null
}
detect_status() {  # <json> -> the published status, jq's spacing removed
    printf '%s' "$1" | tr -d ' \n' | sed -n 's/.*"status":"\([a-z_]*\)".*/\1/p'
}
detect_flat() {  # <json> -> the whole object on one line
    printf '%s' "$1" | tr -d ' \n'
}

write_tokenless_stub
detect_out="$(detect_env "$PREFIX/bin:$SANDBOX/bin:/usr/bin:/bin")"
detect_rc=$?
if [ "$detect_rc" -eq 0 ]; then
    pass "detect stays fail-open with the binary present"
else
    fail "detect exited $detect_rc with the binary present"
fi
if [ "$(detect_status "$detect_out")" = installable ]; then
    pass "detect publishes installable, not ready, for a binary on PATH"
else
    fail "detect published '$(detect_status "$detect_out")' for a binary on PATH"
fi
case "$(detect_flat "$detect_out")" in
    *'"installed":true'*) pass "detect still reports the binary it found" ;;
    *) fail "detect dropped the installed field: $detect_out" ;;
esac

# An explicit CODEX_BIN is authoritative: a pin that does not resolve must not
# be reported as installable, because install.sh would then print "skipping
# plugin registration" and exit 0 having registered nothing.
detect_out="$(env -i PATH="$SANDBOX/bin:/usr/bin:/bin" HOME="$FAKE_HOME" \
    XDG_DATA_HOME="$XDG" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    ANOLISA_COMPONENT=tokenless ANOLISA_TARGET=codex \
    CODEX_BIN="$SANDBOX/absent-codex" bash "$DETECT_SH" 2>/dev/null)"
detect_rc=$?
if [ "$detect_rc" -eq 0 ]; then
    pass "detect stays fail-open when no codex CLI can be resolved"
else
    fail "detect exited $detect_rc when no codex CLI could be resolved"
fi
if [ "$(detect_status "$detect_out")" = missing_prereqs ]; then
    pass "detect publishes missing_prereqs for an unusable CODEX_BIN pin"
else
    fail "detect published '$(detect_status "$detect_out")' for an unusable CODEX_BIN pin"
fi

rm -f "$TOKENLESS_BIN"
if [ -n "$HOST_BIN" ]; then
    skip "no-binary detect status ($HOST_BIN answers the absolute fallback)"
else
    detect_out="$(detect_env "$SANDBOX/bin:/usr/bin:/bin")"
    detect_rc=$?
    if [ "$detect_rc" -eq 0 ] && [ "$(detect_status "$detect_out")" = installable ]; then
        pass "detect publishes installable without the tokenless binary"
    else
        fail "detect reported rc=$detect_rc status='$(detect_status "$detect_out")' without the binary"
    fi
fi

# ── The jq-free branch must still emit parseable JSON ───────────────────────
# A tokenless path holding a double quote used to be interpolated raw into a
# heredoc, so a host without jq received invalid JSON together with exit 0 - and
# a caller that could not parse the status fell back to the exit code and read
# it as a registered adapter.
quoted_dir="$SANDBOX/we\"ird"
mkdir -p "$quoted_dir"
cat > "$quoted_dir/tokenless" <<'STUBEOF'
#!/usr/bin/env bash
[ "${1:-}" = "--version" ] && echo "tokenless 0.0.0-test"
exit 0
STUBEOF
chmod +x "$quoted_dir/tokenless"

# The usual shell tools, but no jq, so the fallback branch is the one that runs.
nojq_bin="$SANDBOX/nojq-bin"
mkdir -p "$nojq_bin"
for tool in bash cat dirname grep head sed tr; do
    tool_path="$(command -v "$tool" 2>/dev/null || true)"
    [ -n "$tool_path" ] && ln -sf "$tool_path" "$nojq_bin/$tool"
done

quoted_out="$(env -i PATH="$quoted_dir:$SANDBOX/bin:$nojq_bin" HOME="$FAKE_HOME" \
    XDG_DATA_HOME="$XDG" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    ANOLISA_COMPONENT=tokenless ANOLISA_TARGET=codex bash "$DETECT_SH" 2>/dev/null)"
quoted_rc=$?
if [ "$quoted_rc" -eq 0 ]; then
    pass "detect stays fail-open on the jq-free path"
else
    fail "detect exited $quoted_rc on the jq-free path"
fi
if command -v python3 >/dev/null 2>&1; then
    if printf '%s' "$quoted_out" | QUOTED_EXPECT="$quoted_dir/tokenless" python3 -c '
import json, os, sys
document = json.load(sys.stdin)
assert document["path"] == os.environ["QUOTED_EXPECT"], document
assert document["installed"] is True, document
assert document["status"] in ("installable", "missing_prereqs"), document
'; then
        pass "the jq-free branch escapes a quoted path into parseable JSON"
    else
        fail "the jq-free branch did not emit parseable JSON: $quoted_out"
    fi
else
    skip "the jq-free branch JSON check (no python3)"
fi

# A form feed in the directory name: escaping only quotes and backslashes still
# produced invalid JSON here, because U+000C may not appear raw in a string.
control_dir="$SANDBOX/$(printf 'bin\ffeed')"
mkdir -p "$control_dir"
cp "$quoted_dir/tokenless" "$control_dir/tokenless"
control_out="$(env -i PATH="$control_dir:$SANDBOX/bin:$nojq_bin" HOME="$FAKE_HOME" \
    XDG_DATA_HOME="$XDG" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
    ANOLISA_COMPONENT=tokenless ANOLISA_TARGET=codex bash "$DETECT_SH" 2>/dev/null)"
control_rc=$?
if [ "$control_rc" -eq 0 ]; then
    pass "detect stays fail-open on a control-character path"
else
    fail "detect exited $control_rc on a control-character path"
fi
if command -v python3 >/dev/null 2>&1; then
    if printf '%s' "$control_out" | CONTROL_EXPECT="$control_dir/tokenless" python3 -c '
import json, os, sys
document = json.load(sys.stdin)
assert document["path"] == os.environ["CONTROL_EXPECT"], document
assert document["installed"] is True, document
assert document["status"] in ("installable", "missing_prereqs"), document
'; then
        pass "the jq-free branch escapes a control character into parseable JSON"
    else
        fail "the jq-free branch did not escape a control character: $control_out"
    fi
else
    skip "the control-character JSON check (no python3)"
fi

# Only the generated pair belongs to this installation.
write_tokenless_stub
new_marketplace_case() {
    XDG="$SANDBOX/xdg $1"
    MARKETPLACE_DIR="$XDG/anolisa/codex-marketplace"
    AGENTS_DIR="$MARKETPLACE_DIR/.agents/plugins"
    PLUGIN_LINK="$MARKETPLACE_DIR/tokenless"
    manifest="$AGENTS_DIR/marketplace.json"
    mkdir -p "$AGENTS_DIR"
}
new_marketplace_case alias
alias_dir="$SANDBOX/alias to codex"
ln -s "$PLUGIN_SRC" "$alias_dir"
if env_for bash "$alias_dir/scripts/install.sh" >/dev/null &&
        env_for bash "$INSTALL_SH" >/dev/null &&
        [[ "$(readlink "$PLUGIN_LINK")" == "$alias_dir" ]] &&
        env_for env TOKENLESS_DEREGISTER_ONLY=1 bash "$UNINSTALL_SH" >/dev/null &&
        [[ ! -e "$MARKETPLACE_DIR" ]]; then
    pass "install via alias, reuse and remove via physical path"
else
    fail "equivalent plugin paths were treated as foreign"
fi
new_marketplace_case orphan
if env_for bash "$INSTALL_SH" >/dev/null && cp "$manifest" "$SANDBOX/generated.json" &&
        rm "$PLUGIN_LINK" &&
        env_for env TOKENLESS_DEREGISTER_ONLY=1 bash "$UNINSTALL_SH" >/dev/null &&
        [[ ! -e "$MARKETPLACE_DIR" ]]; then
    pass "unchanged manifest is removed even when the plugin link is gone"
else
    fail "an orphaned generated manifest survived"
fi

new_marketplace_case copied
cp "$SANDBOX/generated.json" "$manifest"
if env_for env TOKENLESS_DEREGISTER_ONLY=1 bash "$UNINSTALL_SH" >/dev/null 2>&1 &&
        cmp -s "$manifest" "$SANDBOX/generated.json"; then
    pass "a matching manifest copied into an unused marketplace survives"
else
    fail "a matching manifest was mistaken for an installed one"
fi
if env_for bash "$INSTALL_SH" >/dev/null &&
        env_for env TOKENLESS_DEREGISTER_ONLY=1 bash "$UNINSTALL_SH" >/dev/null 2>&1 &&
        [[ ! -L "$PLUGIN_LINK" ]] && cmp -s "$manifest" "$SANDBOX/generated.json"; then
    pass "reusing an existing manifest does not transfer ownership"
else
    fail "installation adopted or changed a local manifest"
fi

new_marketplace_case replaced
if env_for bash "$INSTALL_SH" >/dev/null && rm "$PLUGIN_LINK" "$manifest" &&
        cp "$SANDBOX/generated.json" "$manifest" &&
        env_for env TOKENLESS_DEREGISTER_ONLY=1 bash "$UNINSTALL_SH" >/dev/null 2>&1 &&
        cmp -s "$manifest" "$SANDBOX/generated.json"; then
    pass "a byte-identical replacement survives after the link is lost"
else
    fail "stale ownership evidence removed a replacement"
fi

new_marketplace_case repeat
if env_for bash "$INSTALL_SH" >/dev/null && env_for bash "$INSTALL_SH" >/dev/null; then
    pass "repeated installation accepts the generated marketplace"
else
    fail "repeated installation rejected its own marketplace"
fi
printf 'local notes' > "$MARKETPLACE_DIR/.notes"
printf 'unrelated plugin' > "$AGENTS_DIR/other.json"
if env_for env TOKENLESS_DEREGISTER_ONLY=1 bash "$UNINSTALL_SH" >/dev/null 2>&1 &&
        [[ ! -L "$PLUGIN_LINK" && ! -e "$manifest" ]] &&
        [[ "$(cat "$MARKETPLACE_DIR/.notes")" == "local notes" ]] &&
        [[ "$(cat "$AGENTS_DIR/other.json")" == "unrelated plugin" ]]; then
    pass "confirmed removal prunes only generated files"
else
    fail "confirmed removal lost a local file or left managed files behind"
fi

check_conflict() {
    local label="$1" before output dry_run
    before="$(snapshot_log)"
    for dry_run in 0 1; do
        if output="$(env_for env ANOLISA_DRY_RUN="$dry_run" bash "$INSTALL_SH" 2>&1)" ||
                [[ "$(snapshot_log)" != "$before" ]]; then
            fail "$label: conflicting install reached Codex or reported success"
        else
            expect_line "$label: refuses conflict (dry run $dry_run)" \
                "Conflicting Codex marketplace at $MARKETPLACE_DIR" "$output"
        fi
    done
    if ! env_for env TOKENLESS_DEREGISTER_ONLY=1 CODEX_BIN="$SANDBOX/missing" \
            bash "$UNINSTALL_SH" >/dev/null 2>&1; then
        fail "$label: an unregistered local marketplace blocked deregistration"
    fi
}

new_marketplace_case redirected-owner
cp "$SANDBOX/generated.json" "$manifest"
ln -s "$manifest" "$AGENTS_DIR/.tokenless-manifest"
check_conflict "symlink posing as a manifest ownership record"
if [[ -L "$AGENTS_DIR/.tokenless-manifest" && ! -L "$PLUGIN_LINK" ]] &&
        cmp -s "$manifest" "$SANDBOX/generated.json"; then
    pass "a symlink cannot claim a local manifest"
else
    fail "redirected ownership record changed the marketplace"
fi

new_marketplace_case file
printf 'local file' > "$PLUGIN_LINK"
check_conflict "regular file"
if [[ -f "$PLUGIN_LINK" && "$(cat "$PLUGIN_LINK")" == "local file" && ! -e "$manifest" ]]; then
    pass "ordinary file survives both operations without creating a manifest"
else
    fail "ordinary file overwritten or partial manifest written"
fi

new_marketplace_case dangling
ln -s "$SANDBOX/another checkout" "$PLUGIN_LINK"
check_conflict "foreign dangling link"
if [[ "$(readlink "$PLUGIN_LINK")" == "$SANDBOX/another checkout" && ! -e "$manifest" ]]; then
    pass "a foreign symlink survives"
else
    fail "foreign symlink replaced"
fi

new_marketplace_case custom
printf '%s' '{"name":"anolisa-tokenless","plugins":[{"name":"local"}]}' > "$manifest"
cp "$manifest" "$SANDBOX/original"
check_conflict "custom manifest"
if cmp -s "$manifest" "$SANDBOX/original" && [[ ! -L "$PLUGIN_LINK" ]]; then
    pass "custom manifest survives without a partial link"
else
    fail "custom manifest changed or partial link created"
fi

new_marketplace_case edited
cp "$SANDBOX/original" "$manifest"
ln -s "$PLUGIN_SRC" "$PLUGIN_LINK"
check_conflict "manifest edited after installation"
if cmp -s "$manifest" "$SANDBOX/original" && [[ "$(readlink "$PLUGIN_LINK")" == "$PLUGIN_SRC" ]]; then
    pass "an edited marketplace keeps its source link"
else
    fail "edited marketplace was partially pruned"
fi

new_marketplace_case linked
ln -s "$SANDBOX/original" "$manifest"
check_conflict "linked manifest"
if [[ -L "$manifest" && ! -L "$PLUGIN_LINK" ]] &&
        grep -Fq '"name":"local"' "$SANDBOX/original"; then
    pass "linked manifest and its target survive"
else
    fail "linked manifest or target changed"
fi

new_marketplace_case redirected
mv "$AGENTS_DIR" "$SANDBOX/external"
ln -s "$SANDBOX/external" "$AGENTS_DIR"
check_conflict "redirected metadata directory"
if [[ -L "$AGENTS_DIR" && ! -L "$PLUGIN_LINK" && ! -e "$SANDBOX/external/marketplace.json" ]]; then
    pass "redirected metadata directory is not populated"
else
    fail "redirected metadata directory was modified"
fi

rm -f "$AGENTS_DIR"
mv "$SANDBOX/external" "$AGENTS_DIR"

# Keep returning the same listing after removal to exercise the verification.
write_tokenless_stub
for listing in large failed; do
    data="$SANDBOX/$listing"
    market="$data/anolisa/codex-marketplace"
    expected=0
    if [ "$listing" = large ]; then expected=1; fi
    : > "$STUB_LOG"
    if env_for env TEST_MARKETPLACE_LIST="$listing" XDG_DATA_HOME="$data" \
            bash "$INSTALL_SH" >/dev/null 2>&1 &&
            [ "$(calls 'plugin marketplace remove anolisa-tokenless')" -eq "$expected" ] &&
            [ "$(calls 'plugin marketplace add')" -eq 1 ]; then
        pass "install handles a $listing marketplace listing"
    else
        fail "unexpected registration calls for a $listing marketplace listing"
    fi
    : > "$STUB_LOG"
    env_for env TEST_MARKETPLACE_LIST="$listing" XDG_DATA_HOME="$data" \
        TOKENLESS_DEREGISTER_ONLY=1 bash "$UNINSTALL_SH" --non-interactive >/dev/null 2>&1
    uninstall_rc=$?
    if [ "$uninstall_rc" -eq 1 ] && [ -d "$market" ] &&
            [ "$(calls 'plugin marketplace remove anolisa-tokenless')" -eq "$expected" ] &&
            [ "$(calls 'plugin marketplace list')" -eq "$((expected + 1))" ]; then
        pass "uninstall keeps the marketplace when removal is unconfirmed ($listing listing)"
    else
        fail "uninstall lost track of the marketplace with a $listing listing"
    fi
done

echo ""
# HOME-derived discovery must never select a working-directory-relative CLI.
# The fixture relocates only the two FHS probes into an owned temporary root;
# separate controls exercise the unmodified helper with explicit/PATH pins.
if python3 - "$ADAPTER_DIR/codex/scripts/_common.sh" <<'PY_CODEX_HOME'
import os
import json
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

SOURCE = pathlib.Path(sys.argv.pop(1)).resolve()


class CodexDiscoveryHomeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="codex-home-")
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name).resolve()
        self.cwd = self.root / "cwd"
        self.cwd.mkdir()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.marker = self.root / "executed"
        self.bash = shutil.which("bash")
        self.assertTrue(self.bash, "bash is required for the discovery regression")
        self.local_cli = self.root / "system-local" / "codex"
        self.system_cli = self.root / "system-bin" / "codex"
        source = SOURCE.read_text(encoding="utf-8")
        # Both the command lookup and direct-path loop contain each FHS path.
        for old, new in [("/usr/local/bin/codex", self.local_cli),
                         ("/usr/bin/codex", self.system_cli)]:
            self.assertEqual(source.count(old), 2)
            source = source.replace(old, str(new))
        # detect.sh sources _common.sh from its own directory, so the relocated
        # helper has to sit beside the relocated detector under that exact name
        # for the fixture's rewritten codex probes to be what the detector reads.
        self.helper = self.root / "_common.sh"
        self.helper.write_text(source, encoding="utf-8")
        self.detector_source = SOURCE.parent / "detect.sh"
        self.detector_local = self.root / "system-local" / "tokenless"
        self.detector_system = self.root / "system-bin" / "tokenless"
        detector = self.detector_source.read_text(encoding="utf-8")
        for old, new in [("/usr/local/bin/tokenless", self.detector_local),
                         ("/usr/bin/tokenless", self.detector_system)]:
            probe = '        "' + old + '"'
            self.assertEqual(detector.count(probe), 1)
            detector = detector.replace(probe, '        "' + str(new) + '"')
        self.detector = self.root / "detect.sh"
        self.detector.write_text(detector, encoding="utf-8")
        # dirname is what detect.sh uses to find the sibling _common.sh that
        # resolves the codex CLI behind the published status.
        for name in ["cat", "grep", "head", "jq", "dirname"]:
            executable = shutil.which(name)
            if executable:
                (self.tools / name).symlink_to(executable)

    def seed(self, path, identity):
        path = path.resolve()
        self.assertEqual(os.path.commonpath([str(self.root), str(path)]), str(self.root))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nprintf '%s\\n' " + shlex.quote(identity)
                        + " >> " + shlex.quote(str(self.marker))
                        + "\nprintf 'canary:" + identity + ":%s\\n' \"$1\"\n",
                        encoding="utf-8")
        path.chmod(0o755)
        return path

    def seed_home(self, home):
        base = pathlib.Path(home)
        if not base.is_absolute():
            base = self.cwd / base
        return self.seed(base / ".local/bin/codex", "home")

    def invoke(self, home, pin="", direct=False, raw=False):
        self.clear_marker()
        environment = dict(os.environ)
        environment.update(PATH=str(self.tools), CODEX_BIN=pin)
        if home is None:
            environment.pop("HOME", None)
        else:
            environment["HOME"] = home
        command = 'set -euo pipefail; source "$1"; '
        if direct:
            command += 'command() { if [[ "${1:-}" == "-v" ]]; then return 1; fi; builtin command "$@"; }; '
        command += 'resolve_codex'
        result = subprocess.run([self.bash, "-c", command, "codex-home-test", str(SOURCE if raw else self.helper)],
                                cwd=str(self.cwd), env=environment, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        selected = result.stdout.rstrip("\n")
        canary = ""
        if selected:
            if "/" not in selected:
                found = shutil.which(selected, path=environment["PATH"])
                self.assertTrue(found, "selected command must resolve through the fixture PATH")
                executable = pathlib.Path(found)
            else:
                executable = pathlib.Path(selected)
            if not executable.is_absolute():
                executable = self.cwd / executable
            executable = executable.resolve()
            # A baseline may name a real host binary: never execute it.
            self.assertEqual(os.path.commonpath([str(self.root), str(executable)]),
                             str(self.root), "refusing non-fixture executable: " + selected)
            executed = subprocess.run([str(executable), "argument with spaces"], cwd=str(self.cwd),
                                      env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      universal_newlines=True, check=False)
            self.assertEqual(executed.returncode, 0, executed.stderr)
            canary = executed.stdout
        return selected, canary

    def clear_marker(self):
        if self.marker.exists():
            self.marker.unlink()

    def seed_tokenless(self, path, identity):
        path = self.seed(path, identity)
        path.write_text("#!/bin/sh\n[ \"${1:-}\" = --version ] || exit 2\n"
                        + "printf '%s\\n' " + shlex.quote(identity) + " >> " + shlex.quote(str(self.marker))
                        + "\nprintf 'tokenless 1.2.3\\n'\n", encoding="utf-8")
        return path

    def invoke_detector(self, home, raw=False):
        self.clear_marker()
        environment = dict(os.environ, PATH=str(self.tools))
        if home is None:
            environment.pop("HOME", None)
        else:
            environment["HOME"] = home
        if home == "":
            for suffix in [".local/bin/tokenless", ".local/share/anolisa/tokenless/tokenless", ".local/lib/anolisa/tokenless/tokenless"]:
                self.assertFalse((pathlib.Path("/") / suffix).exists(), "fixture refuses an existing root fallback")
        result = subprocess.run([self.bash, str(self.detector_source if raw else self.detector)],
                                cwd=str(self.cwd), env=environment, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_detector_document(self, document, **expected):
        # "status" describes the codex adapter rather than the tokenless binary
        # these cases assert on, and which of its two values appears depends on
        # whether a codex CLI resolves in the fixture or, for the raw control, on
        # the host. The field set stays exact, so a candidate discovered through
        # a relative HOME still fails as a leaked path.
        self.assertEqual(set(document), set(expected) | {"status"})
        self.assertIn(document["status"], ("installable", "missing_prereqs"))
        self.assertEqual({k: v for k, v in document.items() if k != "status"}, expected)

    def test_detection_ignores_each_relative_home_fallback(self):
        for home in ["relative", "../sibling", "with spaces"]:
            base = (self.cwd / home).resolve()
            for suffix in [".local/bin/tokenless", ".local/share/anolisa/tokenless/tokenless", ".local/lib/anolisa/tokenless/tokenless"]:
                with self.subTest(home=home, suffix=suffix):
                    executable = self.seed_tokenless(base / suffix, "detector-home")
                    try:
                        self.assert_detector_document(self.invoke_detector(home), installed=False)
                        self.assertFalse(self.marker.exists())
                    finally:
                        executable.unlink()

    def test_detection_missing_home_is_read_only_and_fail_open(self):
        for home in [None, ""]:
            self.assert_detector_document(self.invoke_detector(home), installed=False)
            self.assertFalse(self.marker.exists())

    def test_detection_preserves_all_priorities_and_raw_path_lookup(self):
        home = self.root / "absolute detector home"
        user_bin = self.seed_tokenless(home / ".local/bin/tokenless", "user-bin")
        user_share = self.seed_tokenless(home / ".local/share/anolisa/tokenless/tokenless", "user-share")
        user_lib = self.seed_tokenless(home / ".local/lib/anolisa/tokenless/tokenless", "user-lib")
        self.seed_tokenless(self.detector_local, "system-local")
        self.seed_tokenless(self.detector_system, "system-bin")
        path_cli = self.seed_tokenless(self.tools / "tokenless", "path")
        for raw in [False, True]:
            self.assert_detector_document(self.invoke_detector("relative", raw=raw),
                                          installed=True, version="1.2.3", path=str(path_cli))
            self.assertEqual(self.marker.read_text(), "path\n")
        path_cli.unlink()
        for expected in [user_bin, self.detector_local, self.detector_system, user_share, user_lib]:
            self.assert_detector_document(self.invoke_detector(str(home)),
                                          installed=True, version="1.2.3", path=str(expected))
            expected.unlink()

    def test_relative_home_never_executes_a_cwd_candidate(self):
        for home in ["relative", "./relative", "relative/", "with spaces", "../sibling", "~/x", "C:\\fake", " /abs"]:
            self.seed_home(home)
            for direct in [False, True]:
                with self.subTest(home=home, direct=direct):
                    selected, canary = self.invoke(home, direct=direct)
                    self.assertEqual((selected, canary), ("", ""), "selected executable: " + selected + " " + canary)
                    self.assertFalse(self.marker.exists())

    def test_unset_and_empty_home_do_not_crash(self):
        for home in [None, ""]:
            for direct in [False, True]:
                with self.subTest(home=home, direct=direct):
                    self.assertEqual(self.invoke(home, direct=direct), ("", ""))
                    self.assertFalse(self.marker.exists())

    def test_absolute_home_with_spaces_runs_the_cli(self):
        home = str(self.root / "absolute home")
        cli = self.seed_home(home)
        for direct in [False, True]:
            self.assertEqual(self.invoke(home, direct=direct),
                             (str(cli), "canary:home:argument with spaces\n"))
            self.assertEqual(self.marker.read_text(), "home\n")

    def test_path_and_explicit_pin_remain_authoritative(self):
        path_cli = self.seed(self.tools / "codex", "path")
        pin = self.seed(self.root / "pinned cli", "pin")
        home = str(self.root / "home")
        self.seed_home(home)
        for value in [None, "relative", home]:
            self.assertEqual(self.invoke(value), ("codex", "canary:path:argument with spaces\n"))
            self.assertEqual(self.invoke(value, pin="codex"), ("codex", "canary:path:argument with spaces\n"))
            self.assertEqual(self.invoke(value, pin=str(pin)), (str(pin), "canary:pin:argument with spaces\n"))

    def test_unusable_explicit_pin_does_not_fall_back(self):
        self.seed(self.tools / "codex", "path")
        home = str(self.root / "home")
        self.seed_home(home)
        for pin in ["missing-codex", str(self.root / "absent")]:
            self.assertEqual(self.invoke(home, pin=pin), ("", ""))
            self.assertFalse(self.marker.exists())

    def test_codex_system_and_home_discovery_order(self):
        home = str(self.root / "home")
        for direct in [False, True]:
            home_cli = self.seed_home(home)
            self.seed(self.local_cli, "local")
            self.seed(self.system_cli, "system")
            system = [(self.local_cli, "local"), (self.system_cli, "system")]
            order = [(home_cli, "home"), *system] if direct else [*system, (home_cli, "home")]
            for expected, identity in order:
                with self.subTest(direct=direct, identity=identity):
                    self.assertEqual(self.invoke(home, direct=direct),
                                     (str(expected), "canary:" + identity + ":argument with spaces\n"))
                expected.unlink()

    def test_unmodified_source_preserves_explicit_and_path_priority(self):
        path_cli = self.seed(self.tools / "codex", "path")
        pin = self.seed(self.root / "raw pinned cli", "pin")
        self.assertEqual(self.invoke("relative", raw=True),
                         ("codex", "canary:path:argument with spaces\n"))
        self.assertEqual(self.invoke(None, pin=str(pin), raw=True),
                         (str(pin), "canary:pin:argument with spaces\n"))


unittest.main(verbosity=2)
PY_CODEX_HOME
then
    pass "Codex discovery preserves HOME boundaries and resolution priority"
else
    fail "Codex discovery regression failed (requires python3; see diagnostics)"
fi

echo ""
echo "Codex adapter tests: $PASS passed, $FAIL failed, $SKIP skipped"
[ "$FAIL" -eq 0 ]
