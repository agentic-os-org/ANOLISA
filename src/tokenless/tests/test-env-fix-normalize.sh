#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FIX_SRC="${SCRIPT_DIR}/../adapters/tokenless/common/tokenless-env-fix.sh"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

mkdir -p "$TMP_DIR/work" "$TMP_DIR/home" "$TMP_DIR/bin"
cp "$ENV_FIX_SRC" "$TMP_DIR/work/tokenless-env-fix.sh"
chmod +x "$TMP_DIR/work/tokenless-env-fix.sh"

pass() { echo "  PASS: $1"; }
fail() { echo "  FAIL: $1" >&2; exit 1; }

# 1. check normalizes version-constrained strings and prints version
cat > "$TMP_DIR/work/tool-ready-spec.json" << 'JSON'
{
  "_comment": "test spec",
  "_meta": {"version": "1.0"},
  "Shell": {
    "required": ["jq", "rtk>=0.35", "curl>=8.1.2"],
    "recommended": [{"binary": "rg", "package": "ripgrep", "manager": "rpm"}]
  }
}
JSON

check_out="$(HOME="$TMP_DIR/home" bash "$TMP_DIR/work/tokenless-env-fix.sh" check)"
echo "$check_out" | grep -Fq "rtk" || fail "check output missing rtk"
echo "$check_out" | grep -Fq "package: rtk, version: >=0.35" || fail "check did not normalize rtk>=0.35: $check_out"
echo "$check_out" | grep -Fq "package: curl, version: >=8.1.2" || fail "check did not normalize curl>=8.1.2: $check_out"
if echo "$check_out" | grep -Fq "package: rtk>=0.35"; then
  fail "check leaked raw constraint into package name"
fi
pass "check normalizes constrained strings and preserves version"

# 2. fix-all handles constrained string + 2-segment version without invoking package manager
cat > "$TMP_DIR/bin/mocktool" << 'SH'
#!/usr/bin/env bash
echo "mocktool 1.6"
SH
chmod +x "$TMP_DIR/bin/mocktool"

fix_out="$(PATH="$TMP_DIR/bin:$PATH" HOME="$TMP_DIR/home" bash "$TMP_DIR/work/tokenless-env-fix.sh" fix-all '["mocktool>=1.5"]' 2>&1)"
if echo "$fix_out" | grep -Fq "mocktool>=1.5"; then
  fail "fix-all treated raw version constraint as binary name: $fix_out"
fi
pass "fix-all normalizes constrained string and accepts 2-segment version"

# 3. fix-all surfaces jq errors instead of silently returning []
if err_out="$(HOME="$TMP_DIR/home" bash "$TMP_DIR/work/tokenless-env-fix.sh" fix-all 'not-valid-json' 2>&1)"; then
  fail "fix-all should fail on invalid JSON"
fi
echo "$err_out" | grep -Fq "failed to normalize" || fail "fix-all missing error message: $err_out"
pass "fix-all surfaces jq errors on invalid JSON"

# 4. check surfaces jq errors on malformed spec file
echo "{not-valid-json" > "$TMP_DIR/work/tool-ready-spec.json"
if err_out="$(HOME="$TMP_DIR/home" bash "$TMP_DIR/work/tokenless-env-fix.sh" check 2>&1)"; then
  fail "check should fail on malformed spec file"
fi
echo "$err_out" | grep -Fq "failed to normalize" || fail "check missing error message: $err_out"
pass "check surfaces jq errors on malformed spec"

echo "All test-env-fix-normalize checks passed."
