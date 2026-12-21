#!/usr/bin/env bash
# Exercise the read-only Hermes detector against disposable plugin homes.
#
# The detector's verdict drives repair installs, so an incomplete destination
# must not be reported as ready. Each case pins the exit status and the reason
# text that the caller uses to decide whether to install.
set -Eeuo pipefail
trap 'echo "FAIL at line $LINENO: $BASH_COMMAND" >&2' ERR

script_dir="$(cd "$(dirname "$0")" && pwd)"
detector="$script_dir/../adapters/tokenless/hermes/scripts/detect.sh"
sandbox="$(mktemp -d)"
trap 'rm -rf "$sandbox"' EXIT

export HOME="$sandbox/home"
export HERMES_HOME="$sandbox/hermes home"
export ANOLISA_ADAPTER_DIR="$sandbox/resources"
export HERMES_BIN="$sandbox/bin/hermes"
export PATH="$sandbox/bin:/usr/bin:/bin"

src="$ANOLISA_ADAPTER_DIR/hermes"
dst="$HERMES_HOME/plugins/tokenless"
mkdir -p "$src" "$HOME" "$HERMES_HOME" "$sandbox/bin"
: > "$src/__init__.py"
: > "$src/plugin.yaml"
printf '#!/bin/sh\nexit 0\n' > "$HERMES_BIN"
printf '#!/bin/sh\nexit 0\n' > "$sandbox/bin/tokenless"
chmod +x "$HERMES_BIN" "$sandbox/bin/tokenless"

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

expect_no_output() {
    local needle="$1" reason="$2"
    if [[ "$output" == *"$needle"* ]]; then
        echo "Did not expect '$needle' for $reason, got:" >&2
        echo "$output" >&2
        exit 1
    fi
}

# A missing destination is installable.
run_detect
expect_status 1 "a missing destination"
expect_output "not installed (ready to install)" "a missing destination"

# An empty destination reports the files that are missing.
mkdir -p "$dst"
run_detect
expect_status 1 "an empty destination"
expect_output "incomplete (${dst}); missing plugin.yaml __init__.py" "an empty destination"

# A destination with only one entry names the other one.
: > "$dst/plugin.yaml"
run_detect
expect_status 1 "a destination without __init__.py"
expect_output "missing __init__.py" "a destination without __init__.py"
expect_no_output "missing plugin.yaml" "a destination without __init__.py"

# A complete copy is ready.
: > "$dst/__init__.py"
run_detect
expect_status 0 "a complete copy"
expect_output "hermes: ready" "a complete copy"

# A complete pair of links is ready.
rm "$dst/__init__.py" "$dst/plugin.yaml"
ln -s "$src/__init__.py" "$dst/__init__.py"
ln -s "$src/plugin.yaml" "$dst/plugin.yaml"
run_detect
expect_status 0 "a complete link installation"
expect_output "hermes: ready" "a complete link installation"

# A dangling entry link counts as a missing file.
rm "$dst/__init__.py"
ln -s "$sandbox/gone.py" "$dst/__init__.py"
run_detect
expect_status 1 "a dangling entry link"
expect_output "missing __init__.py" "a dangling entry link"

# A directory where a plugin file belongs is not a loadable entry.
rm "$dst/__init__.py"
mkdir "$dst/__init__.py"
run_detect
expect_status 1 "a directory as a plugin file"
expect_output "not a regular file: __init__.py" "a directory as a plugin file"

# A symlink to a directory is not a loadable entry either.
rmdir "$dst/__init__.py"
ln -s "$src" "$dst/__init__.py"
run_detect
expect_status 1 "a symlink to a directory"
expect_output "not a regular file: __init__.py" "a symlink to a directory"

# A dangling destination link is not a plugin directory, so it is installable.
rm -rf "$dst"
ln -s "$sandbox/nowhere" "$dst"
run_detect
expect_status 1 "a dangling destination link"
expect_output "expected a plugin directory" "a dangling destination link"

# A regular file in the destination slot is installable, not ready.
rm "$dst"
: > "$dst"
run_detect
expect_status 1 "a regular file destination"
expect_output "expected a plugin directory" "a regular file destination"
rm "$dst"

# Missing prerequisites still win over install state. Point HERMES_BIN at a
# path that does not exist rather than scrubbing PATH: the detector prepends
# its own absolute directories, so a host-installed runtime would otherwise
# satisfy the prerequisite and turn this case green for the wrong reason.
mkdir -p "$dst"
: > "$dst/__init__.py"
: > "$dst/plugin.yaml"
rc=0
output="$(HERMES_BIN="$sandbox/no-such-hermes" bash "$detector" 2>&1)" || rc=$?
status=$rc
expect_status 2 "a missing hermes CLI"
expect_output "missing prerequisites" "a missing hermes CLI"

# An unset HOME leaves no destination to inspect and stays installable.
rc=0
output="$(env -u HOME -u HERMES_HOME bash "$detector" 2>&1)" || rc=$?
status=$rc
expect_status 1 "an unset HOME"
expect_output "HOME is unset" "an unset HOME"

echo "PASS: Hermes detector"
