#!/usr/bin/env bash
# Regression tests for Darwin Homebrew fallback in claude-code adapter scripts.
set -uo pipefail

PASS=0
FAIL=0
pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-claude-brew-test.XXXXXX)" || exit 1
trap 'rm -rf "$SANDBOX"' EXIT

FAKE_HOME="$SANDBOX/home"
ADAPTER_DIR="$SANDBOX/adapter"
BREW_BIN="$SANDBOX/homebrew/bin"
PATH_BIN="$SANDBOX/path_bin"
LINUX_BIN="$SANDBOX/linux_bin"
mkdir -p "$FAKE_HOME/.claude" "$ADAPTER_DIR" "$BREW_BIN" "$PATH_BIN" "$LINUX_BIN"
cp -R "$SOURCE_ADAPTER_DIR"/. "$ADAPTER_DIR"/ || exit 1

# The entry points prepend /usr/local/bin even under env -i. Exclude that
# host directory in the copies so an Intel Homebrew CLI cannot win lookup.
for script in install.sh detect.sh uninstall.sh; do
    sed '/^export PATH=/s|/usr/local/bin:||' \
        "$SOURCE_ADAPTER_DIR/claude-code/scripts/$script" \
        > "$ADAPTER_DIR/claude-code/scripts/$script" || exit 1
done

INSTALL_SH="$ADAPTER_DIR/claude-code/scripts/install.sh"
DETECT_SH="$ADAPTER_DIR/claude-code/scripts/detect.sh"
UNINSTALL_SH="$ADAPTER_DIR/claude-code/scripts/uninstall.sh"
FIND_SH="$ADAPTER_DIR/claude-code/scripts/find-claude.sh"

cat > "$BREW_BIN/claude" <<'EOF'
#!/usr/bin/env bash
case "$*" in
    --version) echo "1.0.0-brew (Claude Code)"; exit 0 ;;
    "plugin list") echo "tokenless@anolisa-tokenless"; exit 0 ;;
    *) exit 0 ;;
esac
EOF
chmod +x "$BREW_BIN/claude"

cat > "$PATH_BIN/claude" <<'EOF'
#!/usr/bin/env bash
case "$*" in
    --version) echo "1.0.0-path (Claude Code)"; exit 0 ;;
    "plugin list") echo "tokenless@anolisa-tokenless"; exit 0 ;;
    *) exit 0 ;;
esac
EOF
chmod +x "$PATH_BIN/claude"

cat > "$LINUX_BIN/uname" <<'EOF'
#!/usr/bin/env bash
echo "Linux"
EOF
chmod +x "$LINUX_BIN/uname"

# 1. Darwin narrow PATH resolves Homebrew claude across install, detect, uninstall.
if [ "$(uname -s)" = "Darwin" ]; then
    out_install="$(env -i HOME="$FAKE_HOME" PATH="/usr/bin:/bin" ANOLISA_DRY_RUN=1 TOKENLESS_HOMEBREW_DIRS="$BREW_BIN" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$INSTALL_SH" 2>&1)"
    if echo "$out_install" | grep -Fq "DRY-RUN: ${BREW_BIN}/claude plugin install"; then
        pass "install.sh resolves Darwin Homebrew claude under narrow PATH"
    else
        fail "install.sh did not resolve Darwin Homebrew claude: $out_install"
    fi

    out_uninstall="$(env -i HOME="$FAKE_HOME" PATH="/usr/bin:/bin" ANOLISA_DRY_RUN=1 TOKENLESS_HOMEBREW_DIRS="$BREW_BIN" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$UNINSTALL_SH" 2>&1)"
    if echo "$out_uninstall" | grep -Fq "DRY-RUN: ${BREW_BIN}/claude plugin uninstall"; then
        pass "uninstall.sh resolves Darwin Homebrew claude under narrow PATH"
    else
        fail "uninstall.sh did not resolve Darwin Homebrew claude: $out_uninstall"
    fi

    out_detect="$(env -i HOME="$FAKE_HOME" PATH="/usr/bin:/bin" TOKENLESS_DETECT_RETRIES=0 TOKENLESS_DETECT_PLUGIN_RELISTS=0 TOKENLESS_HOMEBREW_DIRS="$BREW_BIN" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$DETECT_SH" 2>&1 || true)"
    if echo "$out_detect" | grep -Fq "present (${BREW_BIN}/claude,"; then
        pass "detect.sh resolves Darwin Homebrew claude under narrow PATH"
    else
        fail "detect.sh did not resolve Darwin Homebrew claude: $out_detect"
    fi

    out_detect_missing="$(env -i HOME="$FAKE_HOME" PATH="/usr/bin:/bin" TOKENLESS_DETECT_RETRIES=0 TOKENLESS_DETECT_PLUGIN_RELISTS=0 TOKENLESS_HOMEBREW_DIRS="" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$DETECT_SH" 2>&1 || true)"
    if echo "$out_detect_missing" | grep -Fq "claude CLI                 missing"; then
        pass "detect.sh reports claude CLI missing when absent everywhere"
    else
        fail "detect.sh did not report missing claude CLI: $out_detect_missing"
    fi

    # 2. Normal PATH takes priority over Homebrew fallback.
    out_path="$(env -i HOME="$FAKE_HOME" PATH="$PATH_BIN:/usr/bin:/bin" ANOLISA_DRY_RUN=1 TOKENLESS_HOMEBREW_DIRS="$BREW_BIN" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$INSTALL_SH" 2>&1)"
    if echo "$out_path" | grep -Fq "DRY-RUN: ${PATH_BIN}/claude plugin install"; then
        pass "PATH claude takes precedence over Homebrew fallback"
    else
        fail "PATH claude did not take precedence: $out_path"
    fi

    # 3. Invalid explicit CLAUDE_BIN must not fall back to Homebrew.
    out_explicit="$(env -i HOME="$FAKE_HOME" PATH="/usr/bin:/bin" ANOLISA_DRY_RUN=1 CLAUDE_BIN="/nonexistent/claude" TOKENLESS_HOMEBREW_DIRS="$BREW_BIN" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$INSTALL_SH" 2>&1)"
    if echo "$out_explicit" | grep -Fq "claude CLI not found (CLAUDE_BIN=/nonexistent/claude)"; then
        pass "explicit invalid CLAUDE_BIN does not fall back to Homebrew"
    else
        fail "explicit invalid CLAUDE_BIN fell back unexpectedly: $out_explicit"
    fi

    # 4. Absent CLI everywhere returns clean skip / missing.
    out_missing="$(env -i HOME="$FAKE_HOME" PATH="/usr/bin:/bin" ANOLISA_DRY_RUN=1 TOKENLESS_HOMEBREW_DIRS="" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$INSTALL_SH" 2>&1)"
    if echo "$out_missing" | grep -Fq "skipping plugin installation"; then
        pass "install.sh skips cleanly when claude is absent everywhere"
    else
        fail "install.sh failed when claude absent: $out_missing"
    fi
fi

# 5. Non-Darwin (Linux) does not use Darwin Homebrew fallback.
out_linux="$(env -i HOME="$FAKE_HOME" PATH="$LINUX_BIN:/usr/bin:/bin" TOKENLESS_HOMEBREW_DIRS="$BREW_BIN" bash -c ". \"$FIND_SH\"; resolve_claude_bin claude" 2>&1)"
rc_linux=$?
if [ "$rc_linux" -ne 0 ] && [ -z "$out_linux" ]; then
    pass "non-Darwin does not fall back to Homebrew"
else
    fail "non-Darwin unexpectedly resolved Homebrew (rc=$rc_linux): $out_linux"
fi

echo "=== Summary: $PASS passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ]
