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
mkdir -p "$FAKE_HOME" "$FAKE_BIN" "$ADAPTER_DIR/opencode/scripts"
cp "$SOURCE_ADAPTER_DIR/opencode/plugin.js" "$ADAPTER_DIR/opencode/plugin.js"
cp "$SOURCE_ADAPTER_DIR/opencode/scripts/"*.sh "$ADAPTER_DIR/opencode/scripts/"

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

if env -u HOME -u TOKENLESS_OPENCODE_CONFIG_DIR -u OPENCODE_CONFIG_DIR \
        -u XDG_CONFIG_HOME ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        OPENCODE_BIN="$FAKE_BIN/opencode" PATH="$FAKE_BIN:$PATH" \
        bash "$INSTALL_SH" >/dev/null 2>"$SANDBOX/install-no-home.err"; then
    fail "installer wrote without a resolvable OpenCode config directory"
else
    pass "installer rejects an unresolved OpenCode config directory"
fi
if env -u HOME -u TOKENLESS_OPENCODE_CONFIG_DIR -u OPENCODE_CONFIG_DIR \
        -u XDG_CONFIG_HOME ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        OPENCODE_BIN="$FAKE_BIN/opencode" PATH="$FAKE_BIN:$PATH" \
        bash "$UNINSTALL_SH" >/dev/null 2>"$SANDBOX/uninstall-no-home.err"; then
    fail "uninstaller proceeded without a resolvable OpenCode config directory"
else
    pass "uninstaller rejects an unresolved OpenCode config directory"
fi
if grep -Fq "cannot resolve the OpenCode config directory" "$SANDBOX/install-no-home.err" &&
        grep -Fq "cannot resolve the OpenCode config directory" "$SANDBOX/uninstall-no-home.err" &&
        ! grep -Fq "unbound variable" "$SANDBOX/install-no-home.err" &&
        ! grep -Fq "unbound variable" "$SANDBOX/uninstall-no-home.err"; then
    pass "no-home lifecycle errors explain how to provide a config root"
else
    fail "no-home lifecycle errors are not actionable"
fi
if [ ! -e "$PLUGIN_LINK" ] && [ ! -L "$PLUGIN_LINK" ]; then
    pass "no-home lifecycle checks do not create a plugin link"
else
    fail "no-home lifecycle checks created a plugin link"
fi

if env -u TOKENLESS_OPENCODE_CONFIG_DIR -u OPENCODE_CONFIG_DIR \
        -u XDG_CONFIG_HOME HOME= ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        OPENCODE_BIN="$FAKE_BIN/opencode" PATH="$FAKE_BIN:$PATH" \
        bash "$INSTALL_SH" >/dev/null 2>"$SANDBOX/install-empty-home.err"; then
    fail "installer accepted an empty HOME without a config override"
else
    pass "installer rejects an empty HOME without a config override"
fi
if grep -Fq "cannot resolve the OpenCode config directory" "$SANDBOX/install-empty-home.err" &&
        ! grep -Fq "unbound variable" "$SANDBOX/install-empty-home.err"; then
    pass "empty-HOME installer error is actionable"
else
    fail "empty-HOME installer error is not actionable"
fi

RELATIVE_HOME="$SANDBOX/relative-home"
if (
    cd "$SANDBOX"
    env -u TOKENLESS_OPENCODE_CONFIG_DIR -u OPENCODE_CONFIG_DIR \
        -u XDG_CONFIG_HOME HOME="relative-home" \
        ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" OPENCODE_BIN="$FAKE_BIN/opencode" \
        PATH="$FAKE_BIN:$PATH" bash "$INSTALL_SH" \
        >/dev/null 2>"$SANDBOX/install-relative-home.err"
); then
    fail "installer accepted a relative HOME without a config override"
else
    pass "installer rejects a relative HOME without a config override"
fi
if [ ! -e "$RELATIVE_HOME" ] &&
        grep -Fq "cannot resolve the OpenCode config directory" "$SANDBOX/install-relative-home.err" &&
        ! grep -Fq "unbound variable" "$SANDBOX/install-relative-home.err"; then
    pass "relative HOME cannot create a working-directory config tree"
else
    fail "relative HOME created or mishandled a config tree"
fi

# A configured override takes precedence even when HOME is usable. Relative
# overrides must fail rather than silently falling through to HOME.
for CONFIG_VAR in TOKENLESS_OPENCODE_CONFIG_DIR OPENCODE_CONFIG_DIR XDG_CONFIG_HOME; do
    FALLBACK_LINK="$FAKE_HOME/.config/opencode/plugins/tokenless.js"
    if env -u TOKENLESS_OPENCODE_CONFIG_DIR -u OPENCODE_CONFIG_DIR \
            -u XDG_CONFIG_HOME HOME="$FAKE_HOME" \
            "$CONFIG_VAR=relative-root" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
            OPENCODE_BIN="$FAKE_BIN/opencode" PATH="$FAKE_BIN:$PATH" \
            bash "$INSTALL_SH" >/dev/null 2>"$SANDBOX/install-relative-${CONFIG_VAR}.err"; then
        fail "installer accepted a relative ${CONFIG_VAR} override"
    else
        pass "installer rejects a relative ${CONFIG_VAR} override"
    fi
    if [ ! -e "$FALLBACK_LINK" ] && [ ! -L "$FALLBACK_LINK" ] &&
            grep -Fq "expected an absolute path" "$SANDBOX/install-relative-${CONFIG_VAR}.err"; then
        pass "relative ${CONFIG_VAR} does not fall back to HOME"
    else
        fail "relative ${CONFIG_VAR} fell back to HOME or hid its error"
    fi
done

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

mkdir -p "$(dirname "$PLUGIN_LINK")"
printf '%s\n' 'export const ForeignPlugin = async () => ({})' > "$PLUGIN_LINK"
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

echo ""
echo "OpenCode adapter tests: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
