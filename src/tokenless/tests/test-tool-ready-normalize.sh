#!/usr/bin/env bash
set -euo pipefail

if ! command -v jq >/dev/null 2>&1; then
  echo "SKIP: test-tool-ready-normalize.sh (jq not installed)"
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOK="$SCRIPT_DIR/../adapters/tokenless/common/hooks/tool_ready_hook.sh"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

pass() { echo "  PASS: $1"; }
fail() { echo "  FAIL: $1" >&2; exit 1; }

# Extract helper functions from tool_ready_hook.sh (mirrors test-tool-ready-readable-fixer.sh)
HELPERS="$TMP_DIR/helpers.sh"
awk '
  /^normalize_deps\(\)/ { copy=1 }
  /^REQUIRED=\$\(normalize_deps/ { copy=0 }
  /^version_ge\(\)/ { copy=1 }
  /^# --- Check permissions ---/ { copy=0 }
  copy { print }
' "$HOOK" > "$HELPERS"

USER_HOME="$TMP_DIR/home"
mkdir -p "$USER_HOME" "$TMP_DIR/bin"
# shellcheck source=/dev/null
source "$HELPERS"

# 1. Valid strings (plain, >=, >, 3-segment) and object pass-through
r1="$(normalize_deps '["jq","rtk>=0.35","tool>1.0","curl>=8.1.2",{"binary":"rg","package":"ripgrep","manager":"rpm"}]')"
[ "$(echo "$r1" | jq 'length')" -eq 5 ] || fail "expected 5 normalized entries: $r1"
[ "$(echo "$r1" | jq -r '.[1].binary')" = "rtk" ] || fail "rtk binary mismatch: $r1"
[ "$(echo "$r1" | jq -r '.[1].version')" = ">=0.35" ] || fail "rtk version mismatch: $r1"
[ "$(echo "$r1" | jq -r '.[2].binary')" = "tool" ] || fail "tool>1.0 binary mismatch: $r1"
[ "$(echo "$r1" | jq -r '.[2].version')" = ">1.0" ] || fail "tool>1.0 version mismatch: $r1"
[ "$(echo "$r1" | jq -r '.[4].package')" = "ripgrep" ] || fail "object passthrough mismatch: $r1"
pass "normalize_deps handles >=, >, 3-segment versions, and objects"

# 2. Pre-release, range, v-prefix, and whitespace-padded constraints (B-1)
r_b1="$(normalize_deps '["mocktool>=1.6.0-rc1","mocktool>=1.0,<2.0","mocktool>=v1.6.0","mocktool >= 1.6"]')"
[ "$(echo "$r_b1" | jq 'length')" -eq 4 ] || fail "expected 4 B-1 entries: $r_b1"
[ "$(echo "$r_b1" | jq -r '.[0].binary')" = "mocktool" ] || fail "rc1 binary mismatch: $r_b1"
[ "$(echo "$r_b1" | jq -r '.[0].version')" = ">=1.6.0" ] || fail "rc1 version mismatch: $r_b1"
[ "$(echo "$r_b1" | jq -r '.[1].binary')" = "mocktool" ] || fail "range binary mismatch: $r_b1"
[ "$(echo "$r_b1" | jq -r '.[1].version')" = ">=1.0" ] || fail "range version mismatch: $r_b1"
[ "$(echo "$r_b1" | jq -r '.[2].binary')" = "mocktool" ] || fail "v-prefix binary mismatch: $r_b1"
[ "$(echo "$r_b1" | jq -r '.[2].version')" = ">=v1.6.0" ] || fail "v-prefix version mismatch: $r_b1"
[ "$(echo "$r_b1" | jq -r '.[3].binary')" = "mocktool" ] || fail "spaced binary mismatch: $r_b1"
[ "$(echo "$r_b1" | jq -r '.[3].version')" = ">=1.6" ] || fail "spaced version mismatch: $r_b1"
pass "normalize_deps handles pre-release, range, v-prefix, and whitespace constraints"

# 3. Invalid version tokens without digits must not crash jq or drop sibling entries
r2="$(normalize_deps '["jq","foo=abc","bad>=."]')"
[ "$(echo "$r2" | jq 'length')" -eq 3 ] || fail "malformed entry dropped sibling deps: $r2"
[ "$(echo "$r2" | jq -r '.[0].binary')" = "jq" ] || fail "sibling jq lost: $r2"
[ -z "$(echo "$r2" | jq -r '.[1].version // empty')" ] || fail "foo=abc should not produce version: $r2"
[ -z "$(echo "$r2" | jq -r '.[2].version // empty')" ] || fail "bad>=. should not produce version: $r2"
pass "normalize_deps preserves sibling entries on non-numeric constraints"

# 4. Invalid JSON input logs warning on stderr and fails open with [] (S-2)
err_file="$TMP_DIR/err.log"
r_bad="$(normalize_deps 'not-valid-json' 2>"$err_file")"
[ "$r_bad" = "[]" ] || fail "expected fail-open [] on invalid JSON, got: $r_bad"
grep -Fq "failed to normalize deps array" "$err_file" || fail "missing stderr warning: $(cat "$err_file")"
pass "normalize_deps logs warning and fails open on invalid JSON"

# 5. check_dep accepts 2-segment installed versions (e.g. jq-1.6 / mocktool-1.6)
cat > "$TMP_DIR/bin/mocktool" << 'SH'
#!/usr/bin/env bash
echo "mocktool-1.6"
SH
chmod +x "$TMP_DIR/bin/mocktool"

st_ok="$(PATH="$TMP_DIR/bin:$PATH" check_dep '{"binary":"mocktool","version":">=1.5"}')"
[ "$st_ok" = "available" ] || fail "expected available for mocktool-1.6 >= 1.5, got: $st_ok"

st_low="$(PATH="$TMP_DIR/bin:$PATH" check_dep '{"binary":"mocktool","version":">=2.0"}')"
[ "$st_low" = "version_low:1.6:2.0" ] || fail "expected version_low:1.6:2.0, got: $st_low"
pass "check_dep extracts and compares 2-segment installed versions"

echo "All test-tool-ready-normalize checks passed."
