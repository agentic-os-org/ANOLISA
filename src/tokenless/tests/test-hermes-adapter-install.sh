#!/usr/bin/env bash
# Exercise the Hermes installer against a disposable plugin home.
set -Eeuo pipefail
trap 'echo "FAIL at line $LINENO: $BASH_COMMAND" >&2' ERR

script_dir="$(cd "$(dirname "$0")" && pwd)"
installer="$script_dir/../adapters/tokenless/hermes/scripts/install.sh"
detector="${installer%/*}/detect.sh"
sandbox="$(mktemp -d)"
trap 'rm -rf "$sandbox"' EXIT
export HOME="$sandbox/home" HERMES_HOME="$sandbox/hermes home"
export HERMES_BIN="$sandbox/hermes-stub" ANOLISA_ADAPTER_DIR="$sandbox/resources"
src="$ANOLISA_ADAPTER_DIR/hermes"
dst="$HERMES_HOME/plugins/tokenless"
mkdir -p "$src" "$dst"
touch "$src/__init__.py" "$src/plugin.yaml"
printf '#!/bin/sh\ntouch "$HERMES_HOME/enabled"\n' > "$HERMES_BIN"
chmod +x "$HERMES_BIN"

assert_refused() {
    local reason="$1" dry_run output
    for dry_run in 1 0; do
        if output="$(ANOLISA_DRY_RUN="$dry_run" bash "$installer" 2>&1)"; then
            echo "Accepted $reason (dry run: $dry_run)" >&2
            exit 1
        fi
        [[ "$output" == *"$reason"* && "$output" == *"before retrying"* ]]
        [[ ! -e "$HERMES_HOME/enabled" ]]
    done
}

# A collision in the second slot must leave the first slot untouched as well.
printf 'local manifest\n' > "$dst/plugin.yaml"
assert_refused "existing local entry"
[[ ! -e "$dst/__init__.py" && ! -L "$dst/__init__.py" ]]
[[ ! -e "$HERMES_HOME/enabled" && "$(cat "$dst/plugin.yaml")" == 'local manifest' ]]
rm "$dst/plugin.yaml"
ln -s missing "$dst/__init__.py"
assert_refused "broken link"
[[ "$(readlink "$dst/__init__.py")" == missing && ! -e "$HERMES_HOME/enabled" ]]
rm "$dst/__init__.py"

mkdir "$sandbox/old-resources"
printf 'older plugin\n' > "$sandbox/old-resources/plugin.yaml"
ln -s "$sandbox/old-resources/plugin.yaml" "$dst/plugin.yaml"
assert_refused "link to a different resource"
[[ "$(readlink "$dst/plugin.yaml")" == "$sandbox/old-resources/plugin.yaml" ]]
[[ "$(cat "$dst/plugin.yaml")" == 'older plugin' && ! -L "$dst/__init__.py" ]]
rm "$dst/plugin.yaml"

rmdir "$dst"
mkdir "$sandbox/other-plugin"
ln -s "$sandbox/other-plugin" "$dst"
assert_refused "expected a plugin directory"
[[ ! -e "$sandbox/other-plugin/plugin.yaml" && ! -e "$HERMES_HOME/enabled" ]]
rm "$dst"

# Exercise the guards on private script copies, leaving the checkout intact.
scripts="$sandbox/incomplete/hermes/scripts"
mkdir -p "$scripts"
cp "$installer" "$detector" "$scripts/"
for script in install.sh detect.sh; do
    expected_rc=1
    if [ "$script" = detect.sh ]; then expected_rc=2; fi
    rc=0
    output="$(bash "$scripts/$script" 2>&1)" || rc=$?
    [[ "$rc" == "$expected_rc" && "$output" == *"[tokenless] ERROR: missing shared path helper:"* ]]

    rc=0
    output="$(cd "$sandbox/other-plugin" && ANOLISA_ADAPTER_DIR=./resources bash "${installer%/*}/$script" 2>&1)" || rc=$?
    [[ "$rc" == "$expected_rc" ]]
    [[ "$output" == *"cannot verify plugin source from relative ANOLISA_ADAPTER_DIR: ./resources/hermes"* ]]
    [[ "$output" == *"Use the original working directory or an absolute ANOLISA_ADAPTER_DIR."* ]]
done

ANOLISA_DRY_RUN=1 bash "$installer"
[[ ! -e "$dst/plugin.yaml" && ! -e "$HERMES_HOME/enabled" ]]
(cd "$sandbox" && ANOLISA_ADAPTER_DIR=./resources bash "$installer")
mkdir "$sandbox/bin"
cp "$HERMES_BIN" "$sandbox/bin/tokenless"
output="$(cd "$sandbox" && PATH="$sandbox/bin:$PATH" ANOLISA_ADAPTER_DIR=./resources bash "$detector")"
[[ "$output" == *"present ($(cd "$src" && pwd -P))"* && "$output" == *"hermes: ready"* ]]
rm "$dst/plugin.yaml"
bash "$installer"
bash "$installer"
[[ -L "$dst/__init__.py" && "$dst/__init__.py" -ef "$src/__init__.py" ]]
[[ -L "$dst/plugin.yaml" && "$dst/plugin.yaml" -ef "$src/plugin.yaml" ]]
[[ -f "$HERMES_HOME/enabled" ]]
