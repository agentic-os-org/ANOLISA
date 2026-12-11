#!/usr/bin/env bash
set -euo pipefail

if ! command -v jq >/dev/null 2>&1; then
  echo "SKIP: test-env-fix-normalize.sh (jq not installed)"
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FIX_SRC="${SCRIPT_DIR}/../adapters/tokenless/common/tokenless-env-fix.sh"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

mkdir -p "$TMP_DIR/work" "$TMP_DIR/home" "$TMP_DIR/bin"
cp "$ENV_FIX_SRC" "$TMP_DIR/work/tokenless-env-fix.sh"
chmod +x "$TMP_DIR/work/tokenless-env-fix.sh"

pass() { echo "  PASS: $1"; }
fail() { echo "  FAIL: $1" >&2; exit 1; }

# 1. check normalizes 1-3 segment version-constrained strings and rejects 4-segment constraints
cat > "$TMP_DIR/work/tool-ready-spec.json" << 'JSON'
{
  "_comment": "test spec",
  "_meta": {"version": "1.0"},
  "Shell": {
    "required": ["jq", "rtk>=0.35", "curl>=8.1.2", "bad>=1.2.3.4"],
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
if echo "$check_out" | grep -Fq "version: >=1.2.3.4"; then
  fail "check should not split 4-segment version constraint"
fi
pass "check normalizes constrained strings, preserves version, and rejects 4-segment constraints"

# 2. fix-all handles constrained string + 2-segment version and reports positive satisfaction
cat > "$TMP_DIR/bin/mocktool" << 'SH'
#!/usr/bin/env bash
echo "mocktool 1.6"
SH
chmod +x "$TMP_DIR/bin/mocktool"

fix_out="$(PATH="$TMP_DIR/bin:$PATH" HOME="$TMP_DIR/home" bash "$TMP_DIR/work/tokenless-env-fix.sh" fix-all '["mocktool>=1.5"]' 2>&1)"
echo "$fix_out" | grep -Fq "[tokenless-env-fix] mocktool: already available (v1.6 satisfies >=1.5)" \
  || fail "fix-all did not verify 2-segment version satisfaction: $fix_out"
pass "fix-all normalizes constrained string and positively verifies 2-segment version"

# 3. fix-all surfaces jq errors instead of silently returning []
if err_out="$(HOME="$TMP_DIR/home" bash "$TMP_DIR/work/tokenless-env-fix.sh" fix-all 'not-valid-json' 2>&1)"; then
  fail "fix-all should fail on invalid JSON"
fi
echo "$err_out" | grep -Fq "failed to normalize" || fail "fix-all missing error message: $err_out"
pass "fix-all surfaces jq errors on invalid JSON"

# 4. check and fix-tool surface jq errors on malformed spec file
echo "{not-valid-json" > "$TMP_DIR/work/tool-ready-spec.json"
if err_out="$(HOME="$TMP_DIR/home" bash "$TMP_DIR/work/tokenless-env-fix.sh" check 2>&1)"; then
  fail "check should fail on malformed spec file"
fi
echo "$err_out" | grep -Fq "failed to normalize" || fail "check missing error message: $err_out"

if err_out="$(HOME="$TMP_DIR/home" bash "$TMP_DIR/work/tokenless-env-fix.sh" fix-tool Shell 2>&1)"; then
  fail "fix-tool should fail on malformed spec file"
fi
echo "$err_out" | grep -Fq "failed to read spec file" || fail "fix-tool missing error message: $err_out"
pass "check and fix-tool surface jq errors on malformed spec"

echo "All test-env-fix-normalize checks passed."
