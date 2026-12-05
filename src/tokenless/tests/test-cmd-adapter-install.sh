#!/usr/bin/env bash
# Regression tests for the Command Code (cmd) mod lifecycle.
set -euo pipefail

PASS=0
FAIL=0
pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

# The settings entry the installer prints is meant to be pasted into
# settings.json, so it has to survive the round trip: extract it, decode it as
# JSON, and require the decoded path to be the link that was actually created.
# An unescaped quote or backslash decodes to nothing and a relative path
# resolves from the host's own working directory; Command Code 1.93.6 reports
# "configured mod path not found" and Mods (0) for both, while the install
# itself still looks like it succeeded.
check_settings_round_trip() {
    label=$1
    output=$2
    expected=$3
    entry="$(printf '%s\n' "$output" | grep -a -m1 -o '{.*}' || true)"
    if [ -z "$entry" ]; then
        fail "$label: the installer printed no settings entry to round-trip"
        return
    fi
    decoded="$(printf '%s' "$entry" |
        python3 -c 'import json, sys; print(json.load(sys.stdin)["mods"]["paths"][0])' 2>/dev/null ||
        printf '<unparseable>')"
    if [ "$decoded" = "$expected" ] && [ -L "$decoded" ]; then
        pass "$label: the printed settings entry decodes back to the installed link"
    else
        fail "$label: the printed entry decoded to '$decoded', expected the link at '$expected'"
    fi
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-cmd-install-test.XXXXXX)"
trap 'rm -rf "$SANDBOX"' EXIT

FAKE_HOME="$SANDBOX/fake home"
FAKE_BIN="$SANDBOX/bin"
ADAPTER_DIR="$SANDBOX/adapter root"
# The location Command Code itself scans; the space in FAKE_HOME keeps the
# lifecycle scripts' path quoting honest.
MODS_DIR="$FAKE_HOME/.commandcode/mods"
mkdir -p "$FAKE_HOME" "$FAKE_BIN" "$ADAPTER_DIR/cmd/scripts"
cp "$SOURCE_ADAPTER_DIR/cmd/tokenless.ts" "$ADAPTER_DIR/cmd/tokenless.ts"
cp "$SOURCE_ADAPTER_DIR/cmd/scripts/"*.sh "$ADAPTER_DIR/cmd/scripts/"

cat > "$FAKE_BIN/cmd" <<'STUBEOF'
#!/usr/bin/env bash
if [ "${1:-}" = "--version" ]; then
    echo "1.82.5-test"
    exit 0
fi
exit 2
STUBEOF
chmod +x "$FAKE_BIN/cmd"

export HOME="$FAKE_HOME"
export PATH="$FAKE_BIN:$PATH"
export ANOLISA_ADAPTER_DIR="$ADAPTER_DIR"

DETECT_SH="$ADAPTER_DIR/cmd/scripts/detect.sh"
INSTALL_SH="$ADAPTER_DIR/cmd/scripts/install.sh"
UNINSTALL_SH="$ADAPTER_DIR/cmd/scripts/uninstall.sh"
MOD_SOURCE="$ADAPTER_DIR/cmd/tokenless.ts"
MOD_LINK="$MODS_DIR/tokenless.ts"

if bash "$DETECT_SH" >/dev/null 2>&1; then
    detect_rc=0
else
    detect_rc=$?
fi
if [ "$detect_rc" -eq 1 ]; then
    pass "detect reports an installable Command Code mod"
else
    fail "detect returned $detect_rc before installation"
fi

if bash "$INSTALL_SH" >/dev/null; then
    pass "Command Code mod installation succeeds"
else
    fail "Command Code mod installation failed"
fi
if [ -L "$MOD_LINK" ] && [ "$(readlink "$MOD_LINK")" = "$MOD_SOURCE" ]; then
    pass "installer creates the expected user-scope mod link"
else
    fail "installer did not create the managed mod link"
fi
if bash "$DETECT_SH" >/dev/null; then
    pass "detect recognizes the installed mod"
else
    fail "detect did not recognize the installed mod"
fi
if bash "$INSTALL_SH" >/dev/null; then
    pass "Command Code mod installation is idempotent"
else
    fail "repeated Command Code mod installation failed"
fi

# Command Code discovers mods through ~/.commandcode/mods, so the link must
# resolve to a real file: a dangling link would surface as a load warning.
if [ -f "$MOD_LINK" ]; then
    pass "the installed mod link resolves to a readable file"
else
    fail "the installed mod link does not resolve"
fi

ADAPTER_ALIAS="$SANDBOX/adapter alias"
ln -s "$ADAPTER_DIR" "$ADAPTER_ALIAS"
export ANOLISA_ADAPTER_DIR="$ADAPTER_ALIAS"
if bash "$DETECT_SH" >/dev/null; then
    pass "detect recognizes the mod through an adapter symlink"
else
    fail "detect rejected an equivalent adapter symlink"
fi
if bash "$INSTALL_SH" >/dev/null; then
    pass "installer recognizes the mod through an adapter symlink"
else
    fail "installer rejected an equivalent adapter symlink"
fi

if bash "$UNINSTALL_SH" >/dev/null; then
    pass "Command Code mod uninstallation succeeds through an adapter symlink"
else
    fail "Command Code mod uninstallation failed"
fi
export ANOLISA_ADAPTER_DIR="$ADAPTER_DIR"
if [ ! -e "$MOD_LINK" ] && [ ! -L "$MOD_LINK" ]; then
    pass "uninstaller removes the managed mod link"
else
    fail "uninstaller left the managed mod link behind"
fi
if bash "$UNINSTALL_SH" >/dev/null; then
    pass "Command Code mod uninstallation is idempotent"
else
    fail "repeated Command Code mod uninstallation failed"
fi

mkdir -p "$(dirname "$MOD_LINK")"
printf '%s\n' 'export default function foreign() {}' > "$MOD_LINK"
foreign_before="$(cksum "$MOD_LINK")"
if bash "$INSTALL_SH" >/dev/null 2>&1; then
    fail "installer replaced an unmanaged mod file"
else
    pass "installer refuses to replace an unmanaged mod file"
fi
if bash "$UNINSTALL_SH" >/dev/null 2>&1; then
    pass "uninstaller leaves an unmanaged mod file without failing"
else
    fail "uninstaller failed for an unmanaged mod file"
fi
if [ "$(cksum "$MOD_LINK")" = "$foreign_before" ]; then
    pass "unmanaged mod file remains unchanged"
else
    fail "unmanaged mod file was modified"
fi

# A dry-run uninstall must preview the removal and leave the live link
# in place, mirroring the installer's ANOLISA_DRY_RUN handling.
rm -f "$MOD_LINK"
bash "$INSTALL_SH" >/dev/null
dry_run_output="$(ANOLISA_DRY_RUN=1 bash "$UNINSTALL_SH" 2>&1)"
if [ $? -eq 0 ] && [ -L "$MOD_LINK" ] && [ "$(readlink "$MOD_LINK")" = "$MOD_SOURCE" ]; then
    pass "dry-run uninstall preserves the managed mod link"
else
    fail "dry-run uninstall removed or damaged the managed mod link"
fi
case "$dry_run_output" in
    *DRY-RUN:*) pass "dry-run uninstall previews the removal" ;;
    *) fail "dry-run uninstall did not print a DRY-RUN preview" ;;
esac
if bash "$UNINSTALL_SH" >/dev/null; then
    pass "real uninstall still removes the managed mod link"
else
    fail "real uninstall stopped working"
fi

# TOKENLESS_CMD_MODS_DIR and COMMANDCODE_HOME are installer-side overrides:
# Command Code scans ~/.commandcode/mods plus the mod files listed in its own
# "mods.paths" setting and reads neither variable, so a link placed anywhere
# else is created but never loaded. The scripts must say so instead of
# reporting a plain success the host cannot honour -- and the remediation they
# print has to be the shape the host accepts, which is the mod file, not the
# directory holding it.
OVERRIDE_DIR="$SANDBOX/override root/mods"
export TOKENLESS_CMD_MODS_DIR="$OVERRIDE_DIR"
override_out="$(bash "$INSTALL_SH" 2>&1)" && override_rc=0 || override_rc=$?
if [ "$override_rc" -eq 0 ] && [ -L "$OVERRIDE_DIR/tokenless.ts" ]; then
    pass "installer honours TOKENLESS_CMD_MODS_DIR"
else
    fail "installer did not create the overridden mod link (rc=$override_rc)"
fi
case "$override_out" in
    *"Command Code scans"*)
        pass "installer warns that an overridden mods directory is not host-scanned" ;;
    *)
        fail "installer reported the overridden mods directory without a warning" ;;
esac
case "$override_out" in
    *"mods.paths"*)
        pass "installer warning names the setting that activates an override" ;;
    *)
        fail "installer warning did not explain how to activate the override" ;;
esac
# Command Code 1.93.6 rejects a directory entry in "mods.paths" with
# "configured mod path not found" and reports Mods (0), so the remediation is
# only usable if it is a mod file path the user can paste into settings.json.
expected_settings='{"mods": {"paths": ["'"$OVERRIDE_DIR"'/tokenless.ts"]}}'
case "$override_out" in
    *"$expected_settings"*)
        pass "installer prints a paste-ready mods.paths entry naming the mod file" ;;
    *)
        fail "installer printed no paste-ready mods.paths entry for $OVERRIDE_DIR/tokenless.ts" ;;
esac
case "$override_out" in
    *"configured mod path not found"*)
        pass "installer says a mods.paths directory entry is rejected by the host" ;;
    *)
        fail "installer did not warn that mods.paths takes files, not directories" ;;
esac
check_settings_round_trip "override" "$override_out" "$OVERRIDE_DIR/tokenless.ts"
if [ ! -e "$MOD_LINK" ] && [ ! -L "$MOD_LINK" ]; then
    pass "an override leaves the host-scanned mods directory untouched"
else
    fail "an override wrote into the host-scanned mods directory"
fi
override_detect_out="$(bash "$DETECT_SH" 2>&1)" && override_detect_rc=0 || override_detect_rc=$?
if [ "$override_detect_rc" -eq 0 ]; then
    pass "detect still reports an installed mod under an override"
else
    fail "detect returned $override_detect_rc for the overridden mod link"
fi
case "$override_detect_out" in
    *"Command Code scans"*)
        pass "detect warns that the overridden mods directory is not host-scanned" ;;
    *)
        fail "detect reported the overridden mod link without a warning" ;;
esac
bash "$UNINSTALL_SH" >/dev/null
unset TOKENLESS_CMD_MODS_DIR

# COMMANDCODE_HOME resolves the same way and carries the same caveat: on its own
# it moves the link without activating the mod.
COMMANDCODE_HOME_DIR="$SANDBOX/commandcode home"
export COMMANDCODE_HOME="$COMMANDCODE_HOME_DIR"
cmd_home_out="$(bash "$INSTALL_SH" 2>&1)" && cmd_home_rc=0 || cmd_home_rc=$?
if [ "$cmd_home_rc" -eq 0 ] && [ -L "$COMMANDCODE_HOME_DIR/mods/tokenless.ts" ]; then
    pass "installer honours COMMANDCODE_HOME"
else
    fail "installer did not create the COMMANDCODE_HOME mod link (rc=$cmd_home_rc)"
fi
case "$cmd_home_out" in
    *"Command Code scans"*)
        pass "installer warns that COMMANDCODE_HOME alone does not activate the mod" ;;
    *)
        fail "installer reported COMMANDCODE_HOME without a warning" ;;
esac

# The remediation that the warning prints is meant to be copied into a shell,
# and this overridden directory contains a space: an unquoted path would split
# into several arguments, so the workaround could not load the inactive mod.
suggested="$(printf '%s\n' "$cmd_home_out" | sed -n 's/.*cmd --mod //p' | head -1)"
if [ -n "$suggested" ]; then
    pass "installer prints a per-session cmd --mod remediation"
    roundtrip="$(eval "printf '%s\n' $suggested" 2>/dev/null)" || roundtrip="<eval failed>"
    roundtrip_args="$(printf '%s\n' "$roundtrip" | grep -c .)" || roundtrip_args=0
    if [ "$roundtrip_args" -eq 1 ] && [ "$roundtrip" = "$COMMANDCODE_HOME_DIR/mods/tokenless.ts" ]; then
        pass "the printed cmd --mod path survives a shell round-trip with a space in it"
    else
        fail "the printed cmd --mod path split into $roundtrip_args argument(s): $roundtrip"
    fi
else
    fail "installer printed no cmd --mod remediation"
fi

# A plain "start a new session" promise is wrong while the override is missing
# from mods.paths, so the reload instruction has to be conditional.
case "$cmd_home_out" in
    *"Start a new Command Code session"*)
        fail "installer promised a plain session reload for an unregistered override" ;;
    *)
        pass "installer does not promise a plain session reload for an unregistered override" ;;
esac
case "$cmd_home_out" in
    *"lists $COMMANDCODE_HOME_DIR/mods/tokenless.ts, start a new Command Code session"*)
        pass "installer ties the session reload to registering the mod file first" ;;
    *)
        fail "installer gave no conditional session-reload instruction for the override" ;;
esac
bash "$UNINSTALL_SH" >/dev/null
unset COMMANDCODE_HOME

# A path a user could realistically choose has to survive JSON serialization:
# the install succeeds either way, so a broken entry only ever shows up as a
# mod the host silently refuses to load.
TRICKY_DIR="$SANDBOX/quote\"back\\slash/mods"
export TOKENLESS_CMD_MODS_DIR="$TRICKY_DIR"
tricky_out="$(bash "$INSTALL_SH" 2>&1)" && tricky_rc=0 || tricky_rc=$?
if [ "$tricky_rc" -eq 0 ] && [ -L "$TRICKY_DIR/tokenless.ts" ]; then
    pass "installer creates the link under a path holding a quote and a backslash"
else
    fail "installer did not create the quote/backslash override link (rc=$tricky_rc)"
fi
check_settings_round_trip "quote-and-backslash override" "$tricky_out" "$TRICKY_DIR/tokenless.ts"
unset TOKENLESS_CMD_MODS_DIR

# A relative override installs against this shell's working directory, but the
# host reads the printed entry from wherever it happens to run, so the script
# has to absolutize the path before printing it.
RELATIVE_DIR="relative mods"
RELATIVE_CWD="$SANDBOX/relative cwd"
mkdir -p "$RELATIVE_CWD"
export TOKENLESS_CMD_MODS_DIR="$RELATIVE_DIR"
relative_out="$(cd "$RELATIVE_CWD" && bash "$INSTALL_SH" 2>&1)" && relative_rc=0 || relative_rc=$?
relative_expected="$(cd "$RELATIVE_CWD" && pwd)/$RELATIVE_DIR/tokenless.ts"
if [ "$relative_rc" -eq 0 ] && [ -L "$relative_expected" ]; then
    pass "installer accepts a relative TOKENLESS_CMD_MODS_DIR"
else
    fail "installer did not create the relative override link (rc=$relative_rc)"
fi
check_settings_round_trip "relative override" "$relative_out" "$relative_expected"
case "$relative_out" in
    *"{\"mods\": {\"paths\": [\"$RELATIVE_DIR/tokenless.ts\"]}}"*)
        fail "the relative override printed a path the host would resolve elsewhere" ;;
    *)
        pass "the relative override is printed as an absolute path" ;;
esac
unset TOKENLESS_CMD_MODS_DIR

# install.sh, detect.sh and uninstall.sh have to agree on where an override
# lives. A literal ~ arriving through the environment is not expanded by the
# assignment, so a script that kept the raw value looked somewhere else: the
# install succeeded, detect reported the mod ready, and uninstall declared it
# already absent while leaving the link on disk.
TILDE_DIR_NAME="tilde mods"
# The unexpanded tilde is the point of the case: that is how the value reaches
# the three scripts from a user's environment.
# shellcheck disable=SC2088
export TOKENLESS_CMD_MODS_DIR="~/$TILDE_DIR_NAME"
TILDE_LINK="$FAKE_HOME/$TILDE_DIR_NAME/tokenless.ts"
tilde_out="$(bash "$INSTALL_SH" 2>&1)" && tilde_rc=0 || tilde_rc=$?
if [ "$tilde_rc" -eq 0 ] && [ -L "$TILDE_LINK" ]; then
    pass "installer expands a literal tilde override into \$HOME"
else
    fail "installer did not create the tilde override link (rc=$tilde_rc)"
fi
check_settings_round_trip "tilde override" "$tilde_out" "$TILDE_LINK"
if bash "$DETECT_SH" >/dev/null 2>&1; then
    pass "detect reports the tilde override as installed"
else
    fail "detect did not report the tilde override as installed"
fi
tilde_rm_out="$(bash "$UNINSTALL_SH" 2>&1)" && tilde_rm_rc=0 || tilde_rm_rc=$?
if [ "$tilde_rm_rc" -eq 0 ] && [ ! -e "$TILDE_LINK" ] && [ ! -L "$TILDE_LINK" ]; then
    pass "uninstall removes the link install created from the same tilde override"
else
    fail "uninstall left the tilde override link in place (rc=$tilde_rm_rc): $tilde_rm_out"
fi
case "$tilde_rm_out" in
    *"already absent"*)
        fail "uninstall reported an installed tilde override as already absent" ;;
    *)
        pass "uninstall does not mistake the tilde override for an absent mod" ;;
esac
unset TOKENLESS_CMD_MODS_DIR

# JSON requires every C0 character to be escaped, and POSIX allows all of them
# in a directory name. The install succeeds either way, so an unescaped byte
# only ever shows up as an entry the host cannot parse.
CONTROL_DIR="$SANDBOX/$(printf 'back\010space')/mods"
export TOKENLESS_CMD_MODS_DIR="$CONTROL_DIR"
control_out="$(bash "$INSTALL_SH" 2>&1)" && control_rc=0 || control_rc=$?
if [ "$control_rc" -eq 0 ] && [ -L "$CONTROL_DIR/tokenless.ts" ]; then
    pass "installer creates the link under a path holding a control character"
else
    fail "installer did not create the control-character override link (rc=$control_rc)"
fi
check_settings_round_trip "control-character override" "$control_out" "$CONTROL_DIR/tokenless.ts"
bash "$UNINSTALL_SH" >/dev/null
unset TOKENLESS_CMD_MODS_DIR

# Without an override the link lands where the host scans it, so nothing warns.
host_out="$(bash "$INSTALL_SH" 2>&1)" && host_rc=0 || host_rc=$?
if [ "$host_rc" -eq 0 ] && [ -L "$MOD_LINK" ]; then
    pass "the host-scanned install still succeeds without overrides"
else
    fail "the host-scanned install failed (rc=$host_rc)"
fi
case "$host_out" in
    *WARNING*) fail "the host-scanned install warned without reason" ;;
    *) pass "the host-scanned install prints no mods-directory warning" ;;
esac
case "$host_out" in
    *"Start a new Command Code session"*)
        pass "the host-scanned install still tells the user to start a new session" ;;
    *)
        fail "the host-scanned install dropped the plain session-reload instruction" ;;
esac

# Without a cmd binary the installer is a no-op and detect reports "absent",
# so a machine that never installed Command Code is left untouched.
rm -f "$FAKE_BIN/cmd"
if bash "$INSTALL_SH" >/dev/null 2>&1; then
    pass "installer skips cleanly when the cmd CLI is absent"
else
    fail "installer failed when the cmd CLI is absent"
fi
if bash "$DETECT_SH" >/dev/null 2>&1; then
    fail "detect reported a usable Command Code without the cmd CLI"
else
    detect_absent_rc=$?
    if [ "$detect_absent_rc" -eq 2 ]; then
        pass "detect exits 2 when the cmd CLI is absent"
    else
        fail "detect returned $detect_absent_rc instead of 2 without the cmd CLI"
    fi
fi

echo ""
echo "Command Code adapter tests: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
