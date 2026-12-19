#!/usr/bin/env bash
# Regression tests for the native Qoder plugin lifecycle.
set -uo pipefail

PASS=0
FAIL=0

pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-qoder-install-test.XXXXXX)"
trap 'rm -rf "$SANDBOX"' EXIT

FAKE_HOME="$SANDBOX/home"
ADAPTER_DIR="$SANDBOX/adapter root"
QODERCLI="$FAKE_HOME/.qoder/bin/qodercli/qodercli"
mkdir -p "$FAKE_HOME/.qoder/bin/qodercli" "$ADAPTER_DIR"
cp -R "$SOURCE_ADAPTER_DIR"/. "$ADAPTER_DIR"/

# Source checkouts contain the version template; packages contain the stamped
# manifest. Stamp only the sandbox copy so this test never modifies the tree.
PLUGIN_TEMPLATE="$ADAPTER_DIR/qoder/.qoder-plugin/plugin.json.in" \
PLUGIN_JSON="$ADAPTER_DIR/qoder/.qoder-plugin/plugin.json" \
python3 - <<'PYEOF'
import os

with open(os.environ["PLUGIN_TEMPLATE"], encoding="utf-8") as source:
    content = source.read().replace("@VERSION@", "0.0.0-test")
with open(os.environ["PLUGIN_JSON"], "w", encoding="utf-8") as target:
    target.write(content)
PYEOF

cat > "$QODERCLI" <<'STUBEOF'
#!/usr/bin/env bash
set -euo pipefail

log="$HOME/.qoder/stub.log"
marker="$HOME/.qoder/native-tokenless-installed"
printf '%s\n' "$*" >> "$log"

if [ "${1:-}" = "plugins" ] && [ "${3:-}" = "--help" ]; then
    if [ "${2:-}" = "list" ] && [ "${QODER_STUB_MISSING_LIST:-0}" = "1" ]; then
        exit 1
    fi
    case "${2:-}" in
        install|list|uninstall|validate) exit 0 ;;
    esac
fi

if [ "${1:-}" = "plugins" ] && [ "${2:-}" = "validate" ]; then
    plugin_root="${3:?plugin root required}"
    PLUGIN_ROOT="$plugin_root" python3 - <<'PYEOF'
import json
import os
import pathlib

root = pathlib.Path(os.environ["PLUGIN_ROOT"])
with (root / ".qoder-plugin/plugin.json").open(encoding="utf-8") as source:
    manifest = json.load(source)
assert manifest["name"] == "tokenless"
assert not (root / "hooks.json").exists()
with (root / "hooks/hooks.json").open(encoding="utf-8") as source:
    hooks = json.load(source)["hooks"]
assert hooks["PreToolUse"] and hooks["PostToolUse"]
commands = list((root / "commands").iterdir())
assert commands and all(path.suffix == ".md" for path in commands)

adapter_root = root.parent
with (adapter_root / "common/tool-ready-spec.json").open(encoding="utf-8") as source:
    ready_spec = json.load(source)
assert {"run_in_terminal", "get_terminal_output"} <= set(ready_spec["Shell"]["aliases"])
assert {"grep_code", "search_file", "list_dir"} <= set(ready_spec["Read"]["aliases"])
assert {"create_file", "search_replace", "delete_file"} <= set(ready_spec["Write"]["aliases"])
assert {"search_web", "fetch_content"} <= set(ready_spec["WebFetch"]["aliases"])
PYEOF
    exit 0
fi

if [ "${1:-}" = "plugins" ] && [ "${2:-}" = "install" ]; then
    src="${3:?plugin path required}"
    [ "${4:-}" = "--scope" ] && [ "${5:-}" = "user" ]
    cache="$HOME/.qoder/plugins/cache/local/tokenless/0.0.0-test"
    rm -rf "$cache"
    mkdir -p "$cache"
    cp -R "$src"/. "$cache"/
    touch "$marker"
    exit 0
fi

if [ "${1:-}" = "plugins" ] && [ "${2:-}" = "list" ] && [ "${3:-}" = "--json" ]; then
    if [ ! -f "$marker" ]; then
        echo '[]'
    elif [ -n "${QODER_STUB_INVENTORY_CASE:-}" ]; then
        python3 - <<'PYEOF'
import json
import os

user = {
    "id": "tokenless@local",
    "scope": "user",
    "enabled": True,
    "resources": {"hooks": ["hooks/hooks.json"]},
}
project = {**user, "scope": "project", "projectPath": "/fixture/another-project"}
local = {**user, "scope": "local", "projectPath": "/fixture/local-project"}
cases = {
    "user-and-project": [user, project],
    "project-and-user": [project, user],
    "user-and-local": [user, local],
    "wrapped-mixed-scopes": {"plugins": [project, local, user]},
    "user-and-unrelated": [user, {**user, "id": "foreign@local"}],
    "project-only": [project],
    "duplicate-user": [user, project, user],
    "disabled-user-and-project": [{**user, "enabled": False}, project],
    "hookless-user-and-project": [{**user, "resources": {"hooks": []}}, project],
}
print(json.dumps(cases[os.environ["QODER_STUB_INVENTORY_CASE"]]))
PYEOF
    elif [ "${QODER_STUB_NO_HOOKS:-0}" = "1" ]; then
        echo '[{"id":"tokenless@local","scope":"user","enabled":true,"resources":{"hooks":[]}}]'
    else
        echo '[{"id":"tokenless@local","scope":"user","enabled":true,"resources":{"hooks":["hooks/hooks.json"]}}]'
    fi
    exit 0
fi

if [ "${1:-}" = "plugins" ] && [ "${2:-}" = "uninstall" ]; then
    [ "${3:-}" = "tokenless" ]
    [ "${4:-}" = "--scope" ] && [ "${5:-}" = "user" ]
    if [ ! -f "$marker" ]; then
        echo 'Plugin "tokenless" is not installed.' >&2
        exit 1
    fi
    if [ "${QODER_STUB_UNINSTALL_FAIL:-0}" = "1" ]; then
        echo 'simulated uninstall failure' >&2
        exit 1
    fi
    rm -f "$marker"
    exit 0
fi

echo "unsupported qodercli invocation: $*" >&2
exit 2
STUBEOF
chmod +x "$QODERCLI"

INSTALL_SH="$ADAPTER_DIR/qoder/scripts/install.sh"
UNINSTALL_SH="$ADAPTER_DIR/qoder/scripts/uninstall.sh"
DETECT_SH="$ADAPTER_DIR/qoder/scripts/detect.sh"
RUN_HOOK_SH="$ADAPTER_DIR/qoder/hooks/run-hook.sh"
SETTINGS="$FAKE_HOME/.qoder/settings.json"

cat > "$SETTINGS" <<'JSONEOF'
{
  "enabledPlugins": {"foreign@local": true},
  "hooks": {"PreToolUse": [{"hooks": [{"command": "keep-me"}]}]}
}
JSONEOF
settings_before="$(cksum "$SETTINGS")"

if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$DETECT_SH" >/dev/null; then
    pass "detect accepts a CLI with the required plugin lifecycle"
else
    fail "detect rejected a compatible qodercli"
fi

if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$INSTALL_SH" >/dev/null; then
    pass "native plugin installation succeeds"
else
    fail "native plugin installation failed"
fi

CACHE="$FAKE_HOME/.qoder/plugins/cache/local/tokenless/0.0.0-test"
if [ -f "$CACHE/hooks/hooks.json" ] && [ ! -f "$CACHE/hooks.json" ]; then
    pass "qodercli receives the native hooks/hooks.json layout"
else
    fail "cached plugin does not use the native hook layout"
fi

# Qoder expands this placeholder when it loads the cached plugin.
# shellcheck disable=SC2016
if grep -Fq '${QODER_PLUGIN_ROOT}/hooks/run-hook.sh' "$CACHE/hooks/hooks.json" && \
        ! grep -Fq 'QODER_TOKENLESS_HOOKS' "$CACHE/hooks/hooks.json"; then
    pass "hook commands preserve the Qoder runtime plugin-root placeholder"
else
    fail "hook commands do not use QODER_PLUGIN_ROOT correctly"
fi

if grep -Fqx "plugins install $ADAPTER_DIR/qoder --scope user" "$FAKE_HOME/.qoder/stub.log"; then
    pass "installer registers the original plugin root at user scope"
else
    fail "installer used an unexpected plugin path or scope"
fi

if [ "$(cksum "$SETTINGS")" = "$settings_before" ]; then
    pass "installer leaves settings.json untouched"
else
    fail "installer modified settings.json"
fi

if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$INSTALL_SH" >/dev/null; then
    pass "native plugin reinstallation is idempotent"
else
    fail "native plugin reinstallation failed"
fi

# The CLI inventory includes installations outside the requested user scope.
while IFS='|' read -r scenario expected_status diagnostic; do
    if inventory_out="$(HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
            QODER_STUB_INVENTORY_CASE="$scenario" bash "$INSTALL_SH" 2>&1)"; then
        inventory_status=0
    else
        inventory_status=$?
    fi
    if [ "$inventory_status" = "$expected_status" ] && \
            printf '%s\n' "$inventory_out" | grep -Fq -- "$diagnostic"; then
        pass "inventory verification: $scenario"
    else
        fail "inventory verification: $scenario (expected exit $expected_status, got $inventory_status)"
        printf '%s\n' "$inventory_out" >&2
    fi
done <<'CASEEOF'
user-and-project|0|installed and activated.
project-and-user|0|installed and activated.
user-and-local|0|installed and activated.
wrapped-mixed-scopes|0|installed and activated.
user-and-unrelated|0|installed and activated.
project-only|1|found 0
duplicate-user|1|found 2
disabled-user-and-project|1|is not enabled
hookless-user-and-project|1|loaded no hook resources
CASEEOF

if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        QODER_STUB_NO_HOOKS=1 bash "$INSTALL_SH" >/dev/null 2>&1; then
    fail "installer accepted an inventory entry with no loaded hooks"
else
    pass "installer rejects an installed plugin with no hook resources"
fi

if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        QODER_STUB_MISSING_LIST=1 bash "$DETECT_SH" >/dev/null 2>&1; then
    fail "detect accepted a CLI without plugins list support"
else
    pass "detect rejects an incomplete plugin lifecycle"
fi

if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$UNINSTALL_SH" >/dev/null; then
    pass "native plugin uninstallation succeeds"
else
    fail "native plugin uninstallation failed"
fi

if [ ! -f "$FAKE_HOME/.qoder/native-tokenless-installed" ] && \
        grep -Fqx "plugins uninstall tokenless --scope user" "$FAKE_HOME/.qoder/stub.log"; then
    pass "uninstaller delegates user-scoped cleanup to qodercli"
else
    fail "uninstaller did not use the native qodercli lifecycle"
fi

uninstall_calls_before=$(grep -Fxc "plugins uninstall tokenless --scope user" \
    "$FAKE_HOME/.qoder/stub.log")
if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$UNINSTALL_SH" >/dev/null; then
    pass "repeated native plugin uninstallation succeeds"
else
    fail "repeated native plugin uninstallation was not idempotent"
fi
uninstall_calls_after=$(grep -Fxc "plugins uninstall tokenless --scope user" \
    "$FAKE_HOME/.qoder/stub.log")
if [ "$uninstall_calls_after" = "$uninstall_calls_before" ]; then
    pass "uninstaller skips qodercli mutation when the user plugin is absent"
else
    fail "uninstaller retried mutation for an absent plugin"
fi

if ! HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$INSTALL_SH" >/dev/null; then
    fail "failed to reinstall plugin for uninstall failure coverage"
fi
if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        QODER_STUB_UNINSTALL_FAIL=1 bash "$UNINSTALL_SH" >/dev/null 2>&1; then
    fail "uninstaller hid a real qodercli failure"
elif [ -f "$FAKE_HOME/.qoder/native-tokenless-installed" ]; then
    pass "uninstaller preserves and reports a real qodercli failure"
else
    fail "failed uninstall unexpectedly removed the plugin marker"
fi
if ! HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$UNINSTALL_SH" >/dev/null; then
    fail "failed to clean up plugin after uninstall failure coverage"
fi

if [ "$(cksum "$SETTINGS")" = "$settings_before" ]; then
    pass "uninstaller leaves settings.json untouched"
else
    fail "uninstaller modified settings.json"
fi

if run_hook_out="$(env -u HOME bash "$RUN_HOOK_SH" missing-hook.py 2>/dev/null)" && \
        [ "$run_hook_out" = "{}" ]; then
    pass "hook wrapper rejects non-allowlisted hooks with HOME unset"
else
    fail "hook wrapper accepted a non-allowlisted hook: ${run_hook_out:-<no output>}"
fi

if traversal_out="$(bash "$RUN_HOOK_SH" ../../../etc/passwd 2>/dev/null)" && \
        [ "$traversal_out" = "{}" ]; then
    pass "hook wrapper rejects paths outside the hook allowlist"
else
    fail "hook wrapper accepted a traversal path: ${traversal_out:-<no output>}"
fi

if RUN_HOOK_TEST_SOURCE="$RUN_HOOK_SH" python3 - <<'PYEOF'
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class HookHomeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="tokenless-qoder-home-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        self.wrapper = self.root / "plugin/hooks/run-hook.sh"
        self.wrapper.parent.mkdir(parents=True)
        self.system_local = self.root / "system-local"
        self.system_share = self.root / "system-share"
        source = Path(os.environ["RUN_HOOK_TEST_SOURCE"]).read_text(encoding="utf-8")
        # Keep host-installed FHS hooks out of this private dispatch namespace.
        # Only the two fixed roots move; all wrapper logic stays unchanged.
        for old, new in (
            ("/usr/local/share/anolisa", self.system_local),
            ("/usr/share/anolisa", self.system_share),
        ):
            self.assertEqual(source.count(old), 1)
            source = source.replace(old, str(new))
        self.wrapper.write_text(source, encoding="utf-8")
        self.marker = self.root / "unexpected-hook-ran"

    def seed_home(self, home: str) -> None:
        base = Path(home)
        if not base.is_absolute():
            base = self.cwd / base
        self.assertEqual(os.path.commonpath([str(base.resolve()), str(self.root)]), str(self.root))
        hook = base / ".local/share/anolisa/adapters/tokenless/common/hooks/tool_ready_hook.sh"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(
            '#!/usr/bin/env bash\n'
            'printf executed >> "$QODER_HOME_TEST_MARKER"\n'
            'printf "selected:%s:%s\\n" "$#" "${1:-}"\n',
            encoding="utf-8",
        )

    def invoke(self, home):
        env = dict(os.environ, QODER_HOME_TEST_MARKER=str(self.marker))
        env.pop("HOME", None)
        if home is not None:
            env["HOME"] = home
        return subprocess.run(
            ["bash", str(self.wrapper), "tool_ready_hook.sh", "argument with spaces"],
            cwd=self.cwd, env=env, capture_output=True, text=True, check=False,
        )

    def test_unset_and_empty_home_fail_open(self) -> None:
        self.seed_home(".")
        for home in (None, ""):
            with self.subTest(home=home):
                result = self.invoke(home)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "{}\n")
                self.assertFalse(self.marker.exists())

    def test_relative_home_cannot_execute_cwd_content(self) -> None:
        for home in ("relative-home", "relative home", ".", "../parent-home"):
            with self.subTest(home=home):
                self.marker.unlink(missing_ok=True)
                self.seed_home(home)
                result = self.invoke(home)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "{}\n")
                self.assertFalse(self.marker.exists())

    def test_absolute_home_with_spaces_preserves_arguments(self) -> None:
        home = str(self.root / "absolute home")
        self.seed_home(home)
        result = self.invoke(home)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "selected:1:argument with spaces\n")
        self.assertEqual(self.marker.read_text(), "executed")

    def seed_system_hook(self) -> None:
        hook = self.system_local / "adapters/tokenless/common/hooks/tool_ready_hook.sh"
        hook.parent.mkdir(parents=True)
        hook.write_text("printf 'system-hook\\n'\n", encoding="utf-8")

    def test_system_hook_remains_available_with_relative_home(self) -> None:
        self.seed_home("relative-home")
        self.seed_system_hook()
        result = self.invoke("relative-home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "system-hook\n")
        self.assertFalse(self.marker.exists())

    def test_bundled_hook_still_precedes_system_and_home(self) -> None:
        self.seed_home("relative-home")
        self.seed_system_hook()
        hook = self.root / "common/hooks/tool_ready_hook.sh"
        hook.parent.mkdir(parents=True)
        hook.write_text("printf 'bundled-hook\\n'\n", encoding="utf-8")
        result = self.invoke("relative-home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "bundled-hook\n")
        self.assertFalse(self.marker.exists())


unittest.main()
PYEOF
then
    pass "hook dispatch trusts only absolute HOME without changing hook precedence"
else
    fail "hook dispatch HOME boundary or hook precedence is incorrect"
fi

# ANOLISA_DRY_RUN previews the two lifecycle actions and touches nothing.
if ! HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$INSTALL_SH" >/dev/null; then
    fail "failed to reinstall plugin for dry-run coverage"
fi
installs_before=$(grep -Fxc "plugins install $ADAPTER_DIR/qoder --scope user"     "$FAKE_HOME/.qoder/stub.log")
uninstalls_before=$(grep -Fxc "plugins uninstall tokenless --scope user"     "$FAKE_HOME/.qoder/stub.log")

dry_uninstall_out="$(HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR"     ANOLISA_DRY_RUN=1 bash "$UNINSTALL_SH" 2>&1)"
case "$dry_uninstall_out" in
    *DRY-RUN:*) pass "dry-run uninstall previews the removal" ;;
    *) fail "dry-run uninstall did not print a DRY-RUN preview" ;;
esac
if [ -f "$FAKE_HOME/.qoder/native-tokenless-installed" ] &&         [ "$(grep -Fxc "plugins uninstall tokenless --scope user"             "$FAKE_HOME/.qoder/stub.log")" = "$uninstalls_before" ]; then
    pass "dry-run uninstall leaves the registration in place"
else
    fail "dry-run uninstall unregistered the plugin"
fi

dry_install_out="$(HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR"     ANOLISA_DRY_RUN=1 bash "$INSTALL_SH" 2>&1)"
case "$dry_install_out" in
    *DRY-RUN:*) pass "dry-run install previews the registration" ;;
    *) fail "dry-run install did not print a DRY-RUN preview" ;;
esac
if [ "$(grep -Fxc "plugins install $ADAPTER_DIR/qoder --scope user"         "$FAKE_HOME/.qoder/stub.log")" = "$installs_before" ]; then
    pass "dry-run install leaves qodercli untouched"
else
    fail "dry-run install still called qodercli"
fi

if HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$UNINSTALL_SH" >/dev/null; then
    pass "real uninstall still removes the registration after the previews"
else
    fail "real uninstall stopped working after the dry-run coverage"
fi

# qodercli lookup in detect.sh, install.sh and uninstall.sh: a versioned CLI
# under a HOME that contains spaces must be found, an unset HOME must fall back
# to qodercli on PATH, and uninstall.sh must fail closed when it can neither
# find qodercli nor inspect the Qoder store. The lookup stub logs every call to
# $LOOKUP_LOG, so assertions check which binary ran rather than message wording.
LOOKUP_LOG="$SANDBOX/lookup.log"
LOOKUP_STUB="$SANDBOX/lookup-stub"
cat > "$LOOKUP_STUB" <<'STUBEOF'
#!/usr/bin/env bash
printf '%s %s\n' "$0" "$*" >> "$LOOKUP_LOG"
# An empty plugin inventory: nothing is registered.
if [ "${1:-} ${2:-}" = "plugins list" ] && [ "${3:-}" != "--help" ]; then
    echo '[]'
    exit 0
fi
case "${1:-} ${2:-}" in
    "plugins install"|"plugins list"|"plugins uninstall"|"plugins validate") exit 0 ;;
esac
exit 2
STUBEOF
chmod +x "$LOOKUP_STUB"

SPACED_HOME="$SANDBOX/home with spaces"
SPACED_CLI="$SPACED_HOME/.qoder/bin/qodercli/qodercli-1.2.3"
mkdir -p "$(dirname "$SPACED_CLI")"
cp "$LOOKUP_STUB" "$SPACED_CLI"
EMPTY_PATH_DIR="$SANDBOX/empty-path"
PATH_ONLY_DIR="$SANDBOX/path-only"
mkdir -p "$EMPTY_PATH_DIR" "$PATH_ONLY_DIR"
cp "$LOOKUP_STUB" "$PATH_ONLY_DIR/qodercli"

# lookup_run <script> <env(1) args...> -- runs a lifecycle script with only the
# given environment changes; sets lookup_status and lookup_out.
lookup_run() {
    local script="$1"
    shift
    : > "$LOOKUP_LOG"
    lookup_status=0
    # Dry-run mode still resolves and probes qodercli but registers nothing.
    lookup_out="$(env "$@" LOOKUP_LOG="$LOOKUP_LOG" ANOLISA_DRY_RUN=1 \
        ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" bash "$script" 2>&1)" || lookup_status=$?
}

for script_name in detect install uninstall; do
    script="$ADAPTER_DIR/qoder/scripts/$script_name.sh"

    lookup_run "$script" HOME="$SPACED_HOME" PATH="$EMPTY_PATH_DIR:/usr/bin:/bin"
    if [ "$lookup_status" -eq 0 ] && grep -qF "$SPACED_CLI plugins" "$LOOKUP_LOG"; then
        pass "$script_name.sh uses the versioned qodercli under a HOME with spaces"
    else
        fail "$script_name.sh missed the versioned qodercli under a HOME with spaces \
(exit $lookup_status): $lookup_out"
    fi

    lookup_run "$script" -u HOME PATH="$PATH_ONLY_DIR:/usr/bin:/bin"
    if [ "$lookup_status" -eq 0 ] && grep -qF "$PATH_ONLY_DIR/qodercli plugins" "$LOOKUP_LOG"; then
        pass "$script_name.sh falls back to qodercli on PATH when HOME is unset"
    else
        fail "$script_name.sh did not fall back to PATH without HOME \
(exit $lookup_status): $lookup_out"
    fi
done

lookup_run "$UNINSTALL_SH" -u HOME PATH="$EMPTY_PATH_DIR:/usr/bin:/bin"
case "$lookup_out" in
    *"unbound variable"*|*"nothing to unregister"*)
        fail "uninstall.sh without HOME or qodercli did not fail closed: $lookup_out" ;;
    *)
        if [ "$lookup_status" -ne 0 ]; then
            pass "uninstall.sh fails closed without HOME or qodercli"
        else
            fail "uninstall.sh reported success without HOME or qodercli: $lookup_out"
        fi ;;
esac

echo ""
echo "Qoder adapter tests: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
