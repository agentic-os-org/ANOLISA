#!/usr/bin/env bash
# Regression tests for the OpenCode local-plugin lifecycle.
set -euo pipefail

PASS=0
FAIL=0
pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-opencode-install-test.XXXXXX)"
trap 'rm -rf "$SANDBOX"' EXIT

FAKE_HOME="$SANDBOX/home"
FAKE_BIN="$SANDBOX/bin"
ADAPTER_DIR="$SANDBOX/adapter root"
CONFIG_DIR="$SANDBOX/config root/opencode"
mkdir -p "$FAKE_HOME" "$FAKE_BIN" "$ADAPTER_DIR/opencode/scripts" "$ADAPTER_DIR/common"
cp "$SOURCE_ADAPTER_DIR/opencode/plugin.js" "$ADAPTER_DIR/opencode/plugin.js"
cp "$SOURCE_ADAPTER_DIR/opencode/scripts/"*.sh "$ADAPTER_DIR/opencode/scripts/"
cp "$SOURCE_ADAPTER_DIR/common/lifecycle-paths.sh" "$ADAPTER_DIR/common/"

cat > "$FAKE_BIN/opencode" <<'STUBEOF'
#!/usr/bin/env bash
if [ "${1:-}" = "--version" ]; then
    echo "1.2.3-test"
    exit 0
fi
exit 2
STUBEOF
chmod +x "$FAKE_BIN/opencode"

export HOME="$FAKE_HOME"
export PATH="$FAKE_BIN:$PATH"
export ANOLISA_ADAPTER_DIR="$ADAPTER_DIR"
export TOKENLESS_OPENCODE_CONFIG_DIR="$CONFIG_DIR"

DETECT_SH="$ADAPTER_DIR/opencode/scripts/detect.sh"
INSTALL_SH="$ADAPTER_DIR/opencode/scripts/install.sh"
UNINSTALL_SH="$ADAPTER_DIR/opencode/scripts/uninstall.sh"
PLUGIN_SOURCE="$ADAPTER_DIR/opencode/plugin.js"
PLUGIN_LINK="$CONFIG_DIR/plugins/tokenless.js"

detect_without_home() {
    env -u HOME -u XDG_CONFIG_HOME -u OPENCODE_CONFIG_DIR -u TOKENLESS_OPENCODE_CONFIG_DIR \
        OPENCODE_BIN="$FAKE_BIN/opencode" "$@" bash "$DETECT_SH"
}

if bash "$DETECT_SH" >/dev/null 2>&1; then
    detect_rc=0
else
    detect_rc=$?
fi
if [ "$detect_rc" -eq 1 ]; then
    pass "detect reports an installable OpenCode plugin"
else
    fail "detect returned $detect_rc before installation"
fi

for home_state in unset empty; do
    home_env=()
    if [ "$home_state" = empty ]; then home_env=(HOME=); fi
    detect_rc=0
    report="$(detect_without_home "${home_env[@]}" 2>&1)" || detect_rc=$?
    if [ "$detect_rc" -eq 1 ] && [[ "$report" == *"plugin not installed"*"HOME is unset"* ]]; then
        pass "detect reports missing config with $home_state HOME"
    else
        fail "detect returned $detect_rc with $home_state HOME: $report"
    fi
done

if bash "$INSTALL_SH" >/dev/null; then
    pass "OpenCode plugin installation succeeds"
else
    fail "OpenCode plugin installation failed"
fi
if [ -L "$PLUGIN_LINK" ] && [ "$(readlink "$PLUGIN_LINK")" = "$PLUGIN_SOURCE" ]; then
    pass "installer creates the expected global plugin link"
else
    fail "installer did not create the managed plugin link"
fi
if bash "$DETECT_SH" >/dev/null; then
    pass "detect recognizes the installed plugin"
else
    fail "detect did not recognize the installed plugin"
fi
for config_key in TOKENLESS_OPENCODE_CONFIG_DIR OPENCODE_CONFIG_DIR XDG_CONFIG_HOME; do
    config_value="$CONFIG_DIR"
    if [ "$config_key" = XDG_CONFIG_HOME ]; then config_value="${CONFIG_DIR%/opencode}"; fi
    if report="$(detect_without_home "$config_key=$config_value" 2>&1)" && [[ "$report" == *"ready (1.2.3-test)"* ]]; then
        pass "detect finds the plugin via $config_key without HOME"
    else
        fail "detect rejected $config_key without HOME: $report"
    fi
done
if bash "$INSTALL_SH" >/dev/null; then
    pass "OpenCode plugin installation is idempotent"
else
    fail "repeated OpenCode plugin installation failed"
fi

ADAPTER_ALIAS="$SANDBOX/adapter alias"
ln -s "$ADAPTER_DIR" "$ADAPTER_ALIAS"
export ANOLISA_ADAPTER_DIR="$ADAPTER_ALIAS"
if bash "$DETECT_SH" >/dev/null; then
    pass "detect recognizes the plugin through an adapter symlink"
else
    fail "detect rejected an equivalent adapter symlink"
fi
if bash "$INSTALL_SH" >/dev/null; then
    pass "installer recognizes the plugin through an adapter symlink"
else
    fail "installer rejected an equivalent adapter symlink"
fi

if bash "$UNINSTALL_SH" >/dev/null; then
    pass "OpenCode plugin uninstallation succeeds through an adapter symlink"
else
    fail "OpenCode plugin uninstallation failed"
fi
export ANOLISA_ADAPTER_DIR="$ADAPTER_DIR"
if [ ! -e "$PLUGIN_LINK" ] && [ ! -L "$PLUGIN_LINK" ]; then
    pass "uninstaller removes the managed plugin link"
else
    fail "uninstaller left the managed plugin link behind"
fi
if bash "$UNINSTALL_SH" >/dev/null; then
    pass "OpenCode plugin uninstallation is idempotent"
else
    fail "repeated OpenCode plugin uninstallation failed"
fi

# Install through the alias itself, then switch releases before any repair.
export ANOLISA_ADAPTER_DIR="$ADAPTER_ALIAS"
if ANOLISA_ADAPTER_DIR="$ADAPTER_ALIAS/././/" bash "$INSTALL_SH" >/dev/null &&
    [ "$PLUGIN_LINK" -ef "$PLUGIN_SOURCE" ] &&
    [ "$(readlink "$PLUGIN_LINK")" = "$ADAPTER_ALIAS/opencode/plugin.js" ]; then
    pass "absolute alias installs the first release"
else
    fail "absolute alias did not install the first release"
fi
cp -R "$ADAPTER_DIR" "$SANDBOX/v2"
rm "$ADAPTER_ALIAS"
ln -s "$SANDBOX/v2" "$ADAPTER_ALIAS"
if [ "$PLUGIN_LINK" -ef "$SANDBOX/v2/opencode/plugin.js" ]; then
    pass "installed plugin follows the release switch immediately"
else
    fail "installed plugin did not follow the release switch"
fi
if bash "$DETECT_SH" >/dev/null; then
    pass "detect recognizes the switched release"
else
    fail "detect rejected the switched release"
fi
if bash "$INSTALL_SH" >/dev/null; then
    pass "install remains idempotent after the release switch"
else
    fail "install failed after the release switch"
fi
if bash "$UNINSTALL_SH" >/dev/null && [ ! -L "$PLUGIN_LINK" ] && [ ! -e "$PLUGIN_LINK" ]; then
    pass "uninstall removes the link after the release switch"
else
    fail "uninstall did not remove the link after the release switch"
    rm -f "$PLUGIN_LINK"
fi
export ANOLISA_ADAPTER_DIR="$ADAPTER_DIR"

# Invoke the bundled scripts through the release alias, with config elsewhere.
CURRENT="$SANDBOX/current"
ln -s "$ADAPTER_DIR" "$CURRENT"
run_bundled() (
    unset ANOLISA_ADAPTER_DIR
    bash "$CURRENT/opencode/scripts/$1.sh"
)
if run_bundled install && [ "$PLUGIN_LINK" -ef "$PLUGIN_SOURCE" ]; then
    pass "bundled scripts infer the first release"
else
    fail "bundled install failed to infer the first release"
fi
rm "$CURRENT"
ln -s "$SANDBOX/v2" "$CURRENT"
if [ "$PLUGIN_LINK" -ef "$SANDBOX/v2/opencode/plugin.js" ]; then
    pass "inferred adapter root follows current before reinstall"
else
    fail "inferred adapter root lost the release alias"
fi
if run_bundled detect; then
    pass "bundled detect recognizes the switched release"
else
    fail "bundled detect rejected the switched release"
fi
if run_bundled install; then
    pass "bundled reinstall succeeds after switching releases"
else
    fail "bundled reinstall rejected the switched release"
fi
if run_bundled uninstall && [ ! -L "$PLUGIN_LINK" ] && [ ! -e "$PLUGIN_LINK" ]; then
    pass "bundled uninstall removes the switched plugin"
else
    fail "bundled uninstall left the switched plugin behind"
    rm -f "$PLUGIN_LINK"
fi

mkdir -p "$SANDBOX/sibling"
run_from() (
    cd "$1" || exit 1
    ANOLISA_ADAPTER_DIR="$2" bash "$3"
)
mkdir -p "$SANDBOX/empty/opencode"
for script in "$INSTALL_SH" "$DETECT_SH"; do
    expected_rc=1
    missing="OpenCode plugin source not found"
    if [ "$script" = "$DETECT_SH" ]; then
        expected_rc=2
        missing="plugin source missing"
    fi
    rc=0
    output="$(run_from "$SANDBOX/sibling" "./adapter root" "$script" 2>&1)" || rc=$?
    if [ "$rc" -eq "$expected_rc" ] &&
        [[ "$output" == *"cannot verify plugin source from relative ANOLISA_ADAPTER_DIR: ./adapter root/opencode/plugin.js"* ]] &&
        [[ "$output" == *"Use the original working directory or an absolute ANOLISA_ADAPTER_DIR."* ]]; then
        pass "$script explains how to resolve a relative root"
    else
        fail "$script returned $rc for an unresolved root: $output"
    fi
    rc=0
    output="$(run_from "$SANDBOX" ./empty "$script" 2>&1)" || rc=$?
    if [ "$rc" -eq "$expected_rc" ] &&
        [[ "$output" == *"$missing: $(cd "$SANDBOX" && pwd -P)/empty/opencode/plugin.js" ]] &&
        [[ "$output" != *"original working directory"* ]]; then
        pass "$script identifies a missing plugin by its resolved path"
    else
        fail "$script returned $rc for a missing plugin: $output"
    fi
done

# Both spellings name existing plugins, so a successful detect is insufficient.
mkdir -p "$SANDBOX/releases/live" "$SANDBOX/releases/adapter root/opencode"
ln -s releases/live "$SANDBOX/entry"
RELEASE_PLUGIN="$SANDBOX/releases/adapter root/opencode/plugin.js"
echo '// release plugin' > "$RELEASE_PLUGIN"
RELATIVE_ROOT="./entry/../adapter root"
if run_from "$SANDBOX" "$RELATIVE_ROOT" "$INSTALL_SH" &&
    [ "$PLUGIN_LINK" -ef "$SANDBOX/$RELATIVE_ROOT/opencode/plugin.js" ] &&
    [ "$PLUGIN_LINK" -ef "$RELEASE_PLUGIN" ]; then
    pass "relative install follows the symlink before resolving .."
else
    fail "relative install selected the wrong plugin through entry/.."
fi
if run_from "$SANDBOX" "$RELATIVE_ROOT" "$DETECT_SH" &&
    run_from "$SANDBOX" "$RELATIVE_ROOT" "$UNINSTALL_SH" && [ ! -L "$PLUGIN_LINK" ]; then
    pass "detect and uninstall handle a symlink before .."
else
    fail "detect or uninstall failed through entry/.."
    rm -f "$PLUGIN_LINK"
fi

if run_from "$SANDBOX" "./adapter root" "$INSTALL_SH"; then
    pass "relative adapter source installs"
else
    fail "relative adapter source failed to install"
fi
physical_source="$(cd "$ADAPTER_DIR/opencode" && pwd -P)/plugin.js"
if [ "$PLUGIN_LINK" -ef "$PLUGIN_SOURCE" ] && [ "$(readlink "$PLUGIN_LINK")" = "$physical_source" ]; then
    pass "relative install creates a usable link with a normalized target"
else
    fail "relative install did not create a usable normalized link"
fi
if run_from "$SANDBOX/sibling" "../adapter root" "$DETECT_SH"; then
    pass "detect resolves the adapter from another working directory"
else
    fail "detect failed from another working directory"
fi
if run_from "$SANDBOX" "adapter root" "$INSTALL_SH"; then
    pass "relative install is idempotent with a different spelling"
else
    fail "relative reinstall failed with a different spelling"
fi
if wrong_dir_output="$(run_from "$SANDBOX/sibling" "./adapter root" "$UNINSTALL_SH" 2>&1)"; then
    fail "uninstall incorrectly reported success for an unresolved relative source"
elif [[ "$wrong_dir_output" == *"absolute ANOLISA_ADAPTER_DIR"* ]] && [ -L "$PLUGIN_LINK" ]; then
    pass "uninstall reports the wrong relative source and preserves the link"
else
    fail "uninstall failed without preserving the link or explaining recovery: $wrong_dir_output"
fi
if run_from "$SANDBOX/sibling" "../adapter root" "$UNINSTALL_SH"; then
    pass "relative uninstall succeeds from another working directory"
else
    fail "relative uninstall failed from another working directory"
fi
if [ ! -L "$PLUGIN_LINK" ] && [ ! -e "$PLUGIN_LINK" ]; then
    pass "relative uninstall from another working directory removes the link"
else
    fail "relative uninstall from another working directory left the link behind"
    rm -f "$PLUGIN_LINK"
fi

mkdir -p "$(dirname "$PLUGIN_LINK")"
ln -s "./adapter root/opencode/plugin.js" "$PLUGIN_LINK"
if stale_output="$(run_from "$SANDBOX" "./adapter root" "$INSTALL_SH" 2>&1)"; then
    fail "installer accepted a dangling legacy relative link"
elif [[ "$stale_output" == *"run scripts/uninstall.sh with the original ANOLISA_ADAPTER_DIR spelling"* ]]; then
    pass "installer gives a recovery hint for a dangling legacy relative link"
else
    fail "installer failed without a legacy recovery hint: $stale_output"
fi
if run_from "$SANDBOX/sibling" "./adapter root" "$UNINSTALL_SH" && [ ! -L "$PLUGIN_LINK" ]; then
    pass "uninstall recognizes and removes a dangling legacy relative link"
else
    fail "uninstall did not remove the dangling legacy relative link"
    rm -f "$PLUGIN_LINK"
fi

foreign_plugin="$SANDBOX/foreign.js"
printf '%s\n' 'export const ForeignPlugin = async () => ({})' > "$foreign_plugin"
ln -s "$foreign_plugin" "$PLUGIN_LINK"
if output="$(run_from "$SANDBOX" "./adapter root" "$UNINSTALL_SH" 2>&1)" &&
    [[ "$output" == *"WARNING: leaving unmanaged path untouched"* ]]; then
    pass "resolved relative uninstall warns and succeeds for a live unmanaged link"
else
    fail "expected a successful unmanaged link warning: $output"
fi
if [ -L "$PLUGIN_LINK" ] && [ "$PLUGIN_LINK" -ef "$foreign_plugin" ]; then
    pass "relative uninstall preserves the live unmanaged link"
else
    fail "relative uninstall changed the live unmanaged link"
fi
rm -f "$PLUGIN_LINK"

cp "$foreign_plugin" "$PLUGIN_LINK"
foreign_before="$(cksum "$PLUGIN_LINK")"
if bash "$INSTALL_SH" >/dev/null 2>&1; then
    fail "installer replaced an unmanaged plugin file"
else
    pass "installer refuses to replace an unmanaged plugin file"
fi
if bash "$UNINSTALL_SH" >/dev/null 2>&1; then
    pass "uninstaller leaves an unmanaged plugin file without failing"
else
    fail "uninstaller failed for an unmanaged plugin file"
fi
if [ "$(cksum "$PLUGIN_LINK")" = "$foreign_before" ]; then
    pass "unmanaged plugin file remains unchanged"
else
    fail "unmanaged plugin file was modified"
fi

# A dry-run uninstall must preview the removal and leave the live link
# in place, mirroring the installer's ANOLISA_DRY_RUN handling.
rm -f "$PLUGIN_LINK"
bash "$INSTALL_SH" >/dev/null
dry_run_output="$(ANOLISA_DRY_RUN=1 bash "$UNINSTALL_SH" 2>&1)"
if [ $? -eq 0 ] && [ -L "$PLUGIN_LINK" ] && [ "$(readlink "$PLUGIN_LINK")" = "$PLUGIN_SOURCE" ]; then
    pass "dry-run uninstall preserves the managed plugin link"
else
    fail "dry-run uninstall removed or damaged the managed plugin link"
fi
case "$dry_run_output" in
    *DRY-RUN:*) pass "dry-run uninstall previews the removal" ;;
    *) fail "dry-run uninstall did not print a DRY-RUN preview" ;;
esac
if bash "$UNINSTALL_SH" >/dev/null; then
    pass "real uninstall still removes the managed plugin link"
else
    fail "real uninstall stopped working"
fi

# A dry-run install must name every write the real path performs - including the
# plugin directory it creates when it is missing - and perform none of them.
rm -f "$PLUGIN_LINK"
rm -rf "$CONFIG_DIR/plugins"
dry_install_output="$(ANOLISA_DRY_RUN=1 bash "$INSTALL_SH" 2>&1)"
case "$dry_install_output" in
    *"DRY-RUN: mkdir -p $CONFIG_DIR/plugins"*) pass "dry-run install previews the plugin directory it would create" ;;
    *) fail "dry-run install does not name the plugin directory: ${dry_install_output}" ;;
esac
case "$dry_install_output" in
    *"DRY-RUN: ln -s $PLUGIN_SOURCE $PLUGIN_LINK"*) pass "dry-run install previews the plugin link" ;;
    *) fail "dry-run install does not name the plugin link: ${dry_install_output}" ;;
esac
if [ ! -d "$CONFIG_DIR/plugins" ] && [ ! -e "$PLUGIN_LINK" ]; then
    pass "dry-run install creates neither the directory nor the link"
else
    fail "dry-run install wrote to the config directory"
fi

# With the directory already in place the real path creates nothing, so the
# preview must not claim it would.
mkdir -p "$CONFIG_DIR/plugins"
present_output="$(ANOLISA_DRY_RUN=1 bash "$INSTALL_SH" 2>&1)"
case "$present_output" in
    *"mkdir -p $CONFIG_DIR/plugins"*) fail "an existing plugin directory is still previewed as a creation" ;;
    *) pass "an existing plugin directory is not previewed as a creation" ;;
esac

# An executable living in a directory whose name contains spaces must still be
# probed as a single shell word, both through an explicit OPENCODE_BIN override
# and through PATH discovery. The plugin link is absent here, so a working probe
# reports the stub version and exits 1 (detected, not installed) instead of
# exiting 2 with "did not report a version".
rm -f "$PLUGIN_LINK"
SPACED_BIN_DIR="$SANDBOX/bin with spaces"
mkdir -p "$SPACED_BIN_DIR"
cp "$FAKE_BIN/opencode" "$SPACED_BIN_DIR/opencode"

reports_stub_version() {
    case "$1" in
        *"(1.2.3-test)"*) return 0 ;;
        *) return 1 ;;
    esac
}

spaced_override_output="$(OPENCODE_BIN="$SPACED_BIN_DIR/opencode" bash "$DETECT_SH" 2>&1)" && spaced_override_rc=0 || spaced_override_rc=$?
if [ "$spaced_override_rc" -eq 1 ] && reports_stub_version "$spaced_override_output"; then
    pass "detect probes an OPENCODE_BIN override in a directory with spaces"
else
    fail "detect returned $spaced_override_rc for a spaced OPENCODE_BIN override: $spaced_override_output"
fi

spaced_path_output="$(PATH="$SPACED_BIN_DIR:$PATH" bash "$DETECT_SH" 2>&1)" && spaced_path_rc=0 || spaced_path_rc=$?
if [ "$spaced_path_rc" -eq 1 ] && reports_stub_version "$spaced_path_output"; then
    pass "detect probes an opencode found in a PATH directory with spaces"
else
    fail "detect returned $spaced_path_rc for a spaced PATH directory: $spaced_path_output"
fi

bash "$INSTALL_SH" >/dev/null
if OPENCODE_BIN="$SPACED_BIN_DIR/opencode" bash "$DETECT_SH" >/dev/null 2>&1; then
    pass "detect reports a spaced OPENCODE_BIN override as ready once installed"
else
    fail "detect did not report ready for a spaced OPENCODE_BIN override"
fi
if PATH="$SPACED_BIN_DIR:$PATH" bash "$DETECT_SH" >/dev/null 2>&1; then
    pass "detect reports a spaced PATH executable as ready once installed"
else
    fail "detect did not report ready for a spaced PATH executable"
fi
bash "$UNINSTALL_SH" >/dev/null

rm "$ADAPTER_DIR/common/lifecycle-paths.sh"
for script in "$INSTALL_SH" "$DETECT_SH" "$UNINSTALL_SH"; do
    expected_rc=1
    if [ "$script" = "$DETECT_SH" ]; then expected_rc=2; fi
    rc=0
    output="$(bash "$script" 2>&1)" || rc=$?
    if [ "$rc" -ne "$expected_rc" ]; then
        fail "$script returned $rc for a missing path helper, expected $expected_rc"
    elif [[ "$output" == *"[tokenless] ERROR: missing shared path helper:"* ]]; then
        pass "$script reports a missing path helper"
    else
        fail "$script returned an unexpected error: $output"
    fi
done

echo ""
echo "OpenCode adapter tests: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
