#!/usr/bin/env bash
# Exercise the read-only OpenClaw detector against disposable state dirs.
#
# The detector's verdict drives repair installs, so an extension directory
# that exists without the files OpenClaw loads must not be reported as
# installed. Each case pins the exit status and the reason text.
set -Eeuo pipefail
trap 'echo "FAIL at line $LINENO: $BASH_COMMAND" >&2' ERR

script_dir="$(cd "$(dirname "$0")" && pwd)"
detector="$script_dir/../adapters/tokenless/openclaw/scripts/detect.sh"
sandbox="$(mktemp -d)"
trap 'rm -rf "$sandbox"' EXIT

export HOME="$sandbox/home"
export OPENCLAW_HOME="$sandbox/openclaw home"
export OPENCLAW_STATE_DIR="$sandbox/state dir"
export ANOLISA_ADAPTER_DIR="$sandbox/resources"
export OPENCLAW_BIN="$sandbox/bin/openclaw"
export PATH="$sandbox/bin:/usr/bin:/bin"

src="$ANOLISA_ADAPTER_DIR/openclaw"
ext="$OPENCLAW_STATE_DIR/extensions/tokenless"
mkdir -p "$src/dist" "$HOME" "$OPENCLAW_STATE_DIR" "$sandbox/bin"
: > "$src/dist/index.js"

cat > "$OPENCLAW_BIN" <<'STUB'
#!/bin/sh
case "$*" in
    "plugins list --json") printf '%s' "${STUB_PLUGINS_JSON:-[]}" ;;
    "plugins list") printf '%s' "${STUB_PLUGINS_TEXT:-}" ;;
esac
exit 0
STUB
printf '#!/bin/sh\nexit 0\n' > "$sandbox/bin/tokenless"
chmod +x "$OPENCLAW_BIN" "$sandbox/bin/tokenless"

output=""
status=0

run_detect() {
    local rc=0
    output="$(bash "$detector" 2>&1)" || rc=$?
    status=$rc
}

expect_status() {
    local want="$1" reason="$2"
    if [ "$status" -ne "$want" ]; then
        echo "Expected exit $want for $reason, got $status:" >&2
        echo "$output" >&2
        exit 1
    fi
}

expect_output() {
    local needle="$1" reason="$2"
    if [[ "$output" != *"$needle"* ]]; then
        echo "Expected '$needle' for $reason, got:" >&2
        echo "$output" >&2
        exit 1
    fi
}

# A missing extension directory is installable.
run_detect
expect_status 1 "a missing extension directory"
expect_output "not installed (ready to install)" "a missing extension directory"

# An empty extension directory reports every file OpenClaw loads.
mkdir -p "$ext"
run_detect
expect_status 1 "an empty extension directory"
expect_output "missing package.json openclaw.plugin.json dist/index.js" "an empty extension directory"

# A partial directory names only the entries that are absent.
: > "$ext/package.json"
run_detect
expect_status 1 "a directory without the manifest and entry"
expect_output "missing openclaw.plugin.json dist/index.js" "a directory without the manifest and entry"
manifest_line="$(grep 'tokenless plugin' <<<"$output")"
if [[ "$manifest_line" == *"missing package.json"* ]]; then
    echo "Reported an entry that exists as missing: $manifest_line" >&2
    exit 1
fi

# A directory where a plugin file belongs is not loadable.
rm "$ext/package.json"
mkdir "$ext/package.json"
run_detect
expect_status 1 "a directory as a plugin file"
expect_output "not a regular file: package.json" "a directory as a plugin file"

# A symlink to a directory is not a loadable entry either.
rmdir "$ext/package.json"
ln -s "$src" "$ext/package.json"
run_detect
expect_status 1 "a symlink to a directory"
expect_output "not a regular file: package.json" "a symlink to a directory"
rm "$ext/package.json"
: > "$ext/package.json"

# A complete directory is ready.
: > "$ext/openclaw.plugin.json"
mkdir -p "$ext/dist"
: > "$ext/dist/index.js"
run_detect
expect_status 0 "a complete extension directory"
expect_output "installed (${ext})" "a complete extension directory"
expect_output "openclaw: ready" "a complete extension directory"

# A symlink to a regular file is a valid entry: -f dereferences it.
rm "$ext/dist/index.js"
ln -s "$src/dist/index.js" "$ext/dist/index.js"
run_detect
expect_status 0 "a symlink to a regular file"
expect_output "installed (${ext})" "a symlink to a regular file"
rm "$ext/dist/index.js"
: > "$ext/dist/index.js"

# A CLI listing outranks an incomplete directory: the host reports what it
# actually loaded, so the filesystem probe does not run.
rm "$ext/openclaw.plugin.json" "$ext/dist/index.js"
export STUB_PLUGINS_JSON='{"plugins":[{"id":"tokenless"}]}'
run_detect
expect_status 0 "a listed plugin with an incomplete directory"
expect_output "listed" "a listed plugin with an incomplete directory"

# The same holds when the directory is absent.
rm -rf "$ext"
run_detect
expect_status 0 "a listed plugin without a directory"
expect_output "listed" "a listed plugin without a directory"
unset STUB_PLUGINS_JSON

# Missing prerequisites still win over install state.
mkdir -p "$ext/dist"
: > "$ext/package.json"
: > "$ext/openclaw.plugin.json"
: > "$ext/dist/index.js"
rc=0
output="$(OPENCLAW_BIN="$sandbox/no-such-openclaw" bash "$detector" 2>&1)" || rc=$?
status=$rc
expect_status 2 "a missing openclaw CLI"
expect_output "missing prerequisites" "a missing openclaw CLI"

# An unset HOME leaves no state dir to inspect and stays installable.
rc=0
output="$(env -u HOME -u OPENCLAW_HOME -u OPENCLAW_STATE_DIR bash "$detector" 2>&1)" || rc=$?
status=$rc
expect_status 1 "an unset HOME"
expect_output "HOME is unset" "an unset HOME"

echo "PASS: OpenClaw detector"
