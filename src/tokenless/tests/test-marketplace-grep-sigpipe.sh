#!/usr/bin/env bash
# A long marketplace listing must not turn a successful match into a failed
# pipeline: grep -q can close the pipe early and SIGPIPE the writer.
set -uo pipefail

PASS=0
FAIL=0
pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-marketplace-test.XXXXXX)"
trap 'rm -rf "$SANDBOX"' EXIT

FAKE_HOME="$SANDBOX/home"
ADAPTER_DIR="$SANDBOX/adapter dir"
mkdir -p "$FAKE_HOME" "$SANDBOX/bin"
cp -R "$SOURCE_ADAPTER_DIR"/. "$ADAPTER_DIR"/
INSTALL_SH="$ADAPTER_DIR/claude-code/scripts/install.sh"
STUB_LOG="$FAKE_HOME/.claude-stub.log"

cat > "$SANDBOX/bin/claude" <<'STUBEOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$HOME/.claude-stub.log"
case "$*" in
    "plugin marketplace list")
        if [ -f "$HOME/.registered" ]; then echo "anolisa-tokenless"; fi
        # Trailing output makes a grep -q pipe close early. The loop runs in
        # this process so the SIGPIPE kills the stub itself and reaches the
        # pipeline status, as a real CLI's would.
        i=0
        while [ "$i" -lt 200000 ]; do
            echo "other-marketplace-$i"
            i=$((i + 1))
        done ;;
    *) exit 0 ;;
esac
STUBEOF
chmod +x "$SANDBOX/bin/claude"

run_install() {
    env -u ANOLISA_DRY_RUN HOME="$FAKE_HOME" \
        CLAUDE_BIN="$SANDBOX/bin/claude" \
        ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        bash "$INSTALL_SH" >"$SANDBOX/out" 2>&1
}

# Registered + long listing: must succeed and must not try to add again.
: > "$STUB_LOG"
touch "$FAKE_HOME/.registered"
run_install
rc=$?
if [ "$rc" -eq 0 ]; then pass "long registered listing: install succeeds"; else fail "long registered listing: rc=$rc"; fi
if grep -Fq "marketplace add" "$STUB_LOG"; then
    fail "long registered listing: tried to add an existing marketplace"
else
    pass "long registered listing: no duplicate add"
fi

# Genuine miss: must attempt the add.
: > "$STUB_LOG"
rm -f "$FAKE_HOME/.registered"
run_install
if grep -Fq "marketplace add" "$STUB_LOG"; then
    pass "genuine miss: marketplace add attempted"
else
    fail "genuine miss: no marketplace add"
fi

if [ "$FAIL" -gt 0 ]; then exit 1; fi
echo "ALL PASS ($PASS)"
