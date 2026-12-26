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

uninstaller="$(dirname "$installer")/uninstall.sh"
detector="$(dirname "$installer")/detect.sh"
mkdir -p "$HOME/.local/bin"
ln -s /bin/true "$HOME/.local/bin/tokenless"
bash "$detector"
cat > "$HERMES_BIN" <<'STUB'
#!/bin/sh
echo "$*" >> "$HERMES_HOME/cli-calls"
STUB

# Extra files, including hidden files, may share a real installation directory.
printf 'local notes\n' > "$dst/.notes"
ANOLISA_DRY_RUN=1 bash "$uninstaller"
[[ -L "$dst/plugin.yaml" && ! -e "$HERMES_HOME/cli-calls" ]]
bash "$uninstaller"
[[ "$(cat "$dst/.notes")" == 'local notes' ]]
status=0
output="$(bash "$detector")" || status=$?
[[ "$status" -eq 1 && "$output" == *"hermes: not installed"* ]]
[[ ! -L "$dst/plugin.yaml" && ! -L "$dst/__init__.py" ]]
[[ "$(head -n 1 "$HERMES_HOME/cli-calls")" == 'plugins disable tokenless' ]]
! grep -qx 'plugins remove tokenless' "$HERMES_HOME/cli-calls" || exit 1

# A replaced manifest may belong to another local plugin of the same name.
# Preserve both entries and its registration until the conflict is resolved.
rm "$HERMES_HOME/cli-calls"
ln -s "$src/__init__.py" "$dst/__init__.py"
printf 'local manifest\n' > "$dst/plugin.yaml"
for dry_run in 0 1; do
    if ANOLISA_DRY_RUN="$dry_run" bash "$uninstaller"; then exit 1; fi
    [[ ! -e "$HERMES_HOME/cli-calls" && -L "$dst/__init__.py" ]]
    [[ "$(cat "$dst/plugin.yaml")" == 'local manifest' ]]
done
rm "$dst/plugin.yaml"
ln -s missing "$dst/plugin.yaml"
if output="$(bash "$uninstaller" 2>&1)"; then exit 1; fi
[[ "$output" == *"points to missing; expected $src/plugin.yaml"* ]]
[[ "$(readlink "$dst/plugin.yaml")" == missing && ! -e "$HERMES_HOME/cli-calls" ]]
rm "$dst/plugin.yaml" "$dst/.notes" "$src/__init__.py"
# The installer used an absolute symlink. It is still ours if its source vanished.
HERMES_BIN="$sandbox/no-cli" bash "$uninstaller"
[[ ! -e "$dst" ]]
HERMES_BIN="$sandbox/no-cli" bash "$uninstaller"
ln -s "$sandbox/other-plugin" "$dst"
if bash "$uninstaller"; then exit 1; fi
[[ -L "$dst" && ! -e "$HERMES_HOME/cli-calls" ]]

# Another writer can keep the directory alive after the last owned link is gone.
rm "$dst"
touch "$src/__init__.py"
bash "$installer"
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/rmdir" <<'STUB'
#!/bin/sh
printf 'late note\n' > "$1/.notes"
exec /bin/rmdir "$1"
STUB
chmod +x "$HOME/.local/bin/rmdir"
HERMES_BIN="$sandbox/no-cli" bash "$uninstaller"
[[ ! -L "$dst/plugin.yaml" && ! -L "$dst/__init__.py" ]]
[[ "$(cat "$dst/.notes")" == 'late note' ]]
