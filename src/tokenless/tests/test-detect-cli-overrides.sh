#!/usr/bin/env bash
# Exercise CLI resolution without invoking a host agent or requiring a plugin.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin dir" "$tmp/home"
export HOME="$tmp/home" PATH="$tmp/bin dir:$PATH" TOKENLESS_DETECT_RETRIES=0
export TOKENLESS_DETECT_PLUGIN_RELISTS=0 TOKENLESS_DETECT_PLUGIN_RELIST_WINDOW=0
unset OPENCLAW_HOME OPENCLAW_STATE_DIR
stub="$tmp/bin dir/test-agent-override"
printf '#!/usr/bin/env bash\necho 1.0\n' > "$stub"
chmod +x "$stub"

failed=0
check_cli() {
    local output resolved="$3" delimiter=")"
    if [[ "$1" == claude-code ]]; then delimiter=", v"; fi
    if [[ "$3" == test-agent-override ]]; then resolved="$stub"; fi
    output="$(env "$2=$3" bash "adapters/tokenless/$1/scripts/detect.sh" 2>&1 || true)"
    if ! grep -Eq "$4 CLI[[:space:]]+$5" <<< "$output" ||
        { [[ "$5" == present ]] && ! grep -Fq -- "present ($resolved$delimiter" <<< "$output"; }; then
        printf 'Unexpected %s result for %s:\n%s\n' "$1" "$3" "$output" >&2
        failed=1
    fi
}

overrides=(test-agent-override "$stub" missing-agent-override)
if [[ "$OSTYPE" == msys* ]]; then
    overrides+=("$(cygpath -w "$stub")")
fi
for override in "${overrides[@]}"; do
    expected=present
    if [[ "$override" == missing-agent-override ]]; then expected=missing; fi
    check_cli claude-code CLAUDE_BIN "$override" claude "$expected"
    check_cli openclaw OPENCLAW_BIN "$override" openclaw "$expected"
done
exit "$failed"
