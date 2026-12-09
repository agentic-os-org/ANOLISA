#!/usr/bin/env bash
# Regression tests for the QwenPaw plugin install scripts.
set -uo pipefail

PASS=0
FAIL=0

pass() { echo "[PASS] $1"; PASS=$((PASS + 1)); }
fail() { echo "[FAIL] $1" >&2; FAIL=$((FAIL + 1)); }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ADAPTER_DIR="$SCRIPT_DIR/../adapters/tokenless"
SANDBOX="$(mktemp -d -t tokenless-qwenpaw-install-test.XXXXXX)"
trap 'rm -rf "$SANDBOX"' EXIT

FAKE_HOME="$SANDBOX/home"
ADAPTER_DIR="$SANDBOX/adapter root"
QWENPAW_STUB="$FAKE_HOME/.qwenpaw/bin/qwenpaw"
STUB_LOG="$FAKE_HOME/.qwenpaw/stub.log"
PLUGIN_DST="$FAKE_HOME/.qwenpaw/plugins/tokenless"
mkdir -p "$FAKE_HOME/.qwenpaw/bin" "$ADAPTER_DIR" "$SANDBOX/emptybin"
cp -R "$SOURCE_ADAPTER_DIR"/. "$ADAPTER_DIR"/

# Source checkouts contain the version templates; packages contain the
# stamped files. Stamp only the sandbox copy so this test never modifies the tree.
for template in plugin.json requirements.txt; do
    sed -e 's/@WHEEL_VERSION@/0.0.0-test/g' -e 's/@VERSION@/0.0.0-test/g' \
        "$ADAPTER_DIR/qwenpaw/$template.in" > "$ADAPTER_DIR/qwenpaw/$template"
done

cat > "$QWENPAW_STUB" <<'STUBEOF'
#!/usr/bin/env bash
# Mimics `qwenpaw plugin ...`: copies the bundle, prompts on uninstall, and
# exits 0 even on failure, exactly like the real CLI.
set -euo pipefail
log="${QWENPAW_STUB_LOG:-$HOME/.qwenpaw/stub.log}"
printf '%s\n' "$*" >> "$log"
printf 'WORKING_DIR=%s\n' "${QWENPAW_WORKING_DIR:-unset}" >> "$log"
plugins="${QWENPAW_WORKING_DIR:-$HOME/.qwenpaw}/plugins"

if [ "${1:-}" = "plugin" ] && [ "${2:-}" = "install" ]; then
    src="${3:?plugin path required}"
    if [ -n "${QWENPAW_STUB_INTERRUPT_PARENT:-}" ]; then
        kill -s "$QWENPAW_STUB_INTERRUPT_PARENT" "$PPID"
        exit 1
    fi
    if [ "${QWENPAW_STUB_FAIL_INSTALL:-0}" = "1" ]; then
        echo "❌ Failed to install plugin: simulated" >&2
        exit 0
    fi
    dst="$plugins/tokenless"
    if [ -n "${QWENPAW_STUB_REPLACE_DEST:-}" ]; then
        mv "$QWENPAW_STUB_REPLACE_DEST" "$QWENPAW_STUB_REPLACE_DEST.old"
        mkdir -p "$QWENPAW_STUB_REPLACE_DEST"
        printf 'replacement during staging\n' > "$QWENPAW_STUB_REPLACE_DEST/user-data.txt"
    fi
    # Simulate another installer claiming the real destination while this
    # isolated QwenPaw invocation is preparing its bundle.
    if [ -n "${QWENPAW_STUB_RACE_DEST:-}" ]; then
        if [ "${QWENPAW_STUB_RACE_SYMLINK:-0}" = 1 ]; then
            ln -s "$QWENPAW_STUB_RACE_LINK" "$QWENPAW_STUB_RACE_DEST"
        else
            mkdir -p "$QWENPAW_STUB_RACE_DEST"
            printf 'concurrent user data\n' > "$QWENPAW_STUB_RACE_DEST/user-data.txt"
        fi
    fi
    if [ -d "$dst" ] && [ "${4:-}" != "--force" ]; then
        echo "❌ Plugin 'tokenless' already installed. Use --force to overwrite." >&2
        exit 0
    fi
    rm -rf "$dst"
    mkdir -p "$plugins"
    cp -R "$src" "$dst"
    exit 0
fi

if [ "${1:-}" = "plugin" ] && [ "${2:-}" = "uninstall" ]; then
    [ "${3:-}" = "tokenless" ]
    read -r answer || answer=""
    [ "$answer" = "y" ] || exit 1
    if [ "${QWENPAW_STUB_FAIL_UNINSTALL:-0}" = "1" ]; then
        echo "❌ Failed to uninstall plugin: simulated" >&2
        exit 0
    fi
    dst="$plugins/tokenless"
    case "${QWENPAW_STUB_UNINSTALL_MODE:-}" in
        live-link)
            rm -- "$plugins/tokenless.loaded" "$dst"
            ;;
        offline-link)
            [ -L "$dst" ]
            echo "❌ Failed to uninstall plugin: Cannot call rmtree on a symbolic link" >&2
            ;;
        leftovers)
            rm "$dst/plugin.json"
            mkdir -p "$dst/__pycache__"
            ;;
        replace)
            mv "$dst" "$plugins/previous"
            mkdir "$dst"
            printf 'replacement files\n' > "$dst/user-notes.txt"
            ;;
        *) rm -rf "$dst" ;;
    esac
    exit 0
fi

echo "unsupported qwenpaw invocation: $*" >&2
exit 2
STUBEOF
chmod +x "$QWENPAW_STUB"

DETECT_SH="$ADAPTER_DIR/qwenpaw/scripts/detect.sh"
INSTALL_SH="$ADAPTER_DIR/qwenpaw/scripts/install.sh"
UNINSTALL_SH="$ADAPTER_DIR/qwenpaw/scripts/uninstall.sh"

run() { HOME="$FAKE_HOME" ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" ANOLISA_SKIP_WHEEL_PREFLIGHT=1 "$@"; }
# Same harness with the wheel preflight armed; every case below pins the probe
# result through a stub, so the suite never reaches the network.
# QWENPAW_HOME is pinned because install.sh prepends `${QWENPAW_HOME:-$HOME/.qwenpaw}/bin`
# to PATH; an ambient value would add a directory this harness does not control.
run_probe() {
    HOME="$FAKE_HOME" QWENPAW_HOME="$FAKE_HOME/.qwenpaw" \
        ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" ANOLISA_SKIP_WHEEL_PREFLIGHT=0 "$@"
}

run bash "$DETECT_SH" >/dev/null 2>&1
if [ "$?" -eq 1 ]; then
    pass "detect reports installable before installation"
else
    fail "detect did not report installable before installation"
fi

if run bash "$INSTALL_SH" >/dev/null; then
    pass "plugin installation succeeds"
else
    fail "plugin installation failed"
fi

if [ -f "$PLUGIN_DST/plugin.json" ] && [ -f "$PLUGIN_DST/requirements.txt" ]; then
    pass "qwenpaw copied the stamped bundle into its plugins directory"
else
    fail "installed bundle is missing plugin.json or requirements.txt"
fi

if [ "$(cat "$PLUGIN_DST/.tokenless-owner" 2>/dev/null)" = 'anolisa:qwenpaw:1' ] && \
        python3 - "$ADAPTER_DIR/qwenpaw" "$PLUGIN_DST" <<'PY'
import os
import stat
import sys

assert stat.S_IMODE(os.stat(sys.argv[1]).st_mode) == stat.S_IMODE(os.stat(sys.argv[2]).st_mode)
PY
then
    pass "new bundle has an ownership marker and retains its source directory mode"
else
    fail "new bundle is missing its marker or changed its directory mode"
fi

if grep -Fqx "plugin install $ADAPTER_DIR/qwenpaw" "$STUB_LOG" && \
        grep -Fq "WORKING_DIR=$FAKE_HOME/.qwenpaw/plugins/.anolisa-tokenless." "$STUB_LOG" && \
        ! grep -Fq -- '--force' "$STUB_LOG"; then
    pass "installer uses an isolated profile without --force"
else
    fail "installer used an unexpected qwenpaw invocation"
fi

if run bash "$DETECT_SH" >/dev/null; then
    pass "detect reports ready after installation"
else
    fail "detect did not report ready after installation"
fi

printf 'user-created data\n' > "$PLUGIN_DST/user-data.txt"
calls_before="$(wc -l < "$STUB_LOG")"
if run bash "$INSTALL_SH" >"$SANDBOX/matching.out" 2>&1 && \
        [ "$(cat "$PLUGIN_DST/user-data.txt")" = 'user-created data' ] && \
        [ "$(wc -l < "$STUB_LOG")" -eq "$calls_before" ] && \
        grep -q 'did not reinstall their dependencies' "$SANDBOX/matching.out"; then
    pass "matching reinstallation leaves extra files untouched and does not call QwenPaw"
else
    fail "plugin reinstallation failed"
fi
rm -f "$PLUGIN_DST/user-data.txt"

rm -rf "$PLUGIN_DST"
if run env QWENPAW_STUB_FAIL_INSTALL=1 bash "$INSTALL_SH" >/dev/null 2>&1; then
    fail "installer trusted a zero exit status without an installed plugin"
else
    pass "installer fails when qwenpaw exits 0 without installing"
fi

run env ANOLISA_DRY_RUN=1 bash "$INSTALL_SH" >"$SANDBOX/install-dry-run.out"
if [ "$?" -eq 0 ] && grep -q '^DRY-RUN: ' "$SANDBOX/install-dry-run.out" && [ ! -d "$PLUGIN_DST" ]; then
    pass "dry-run install prints the command and changes nothing"
else
    fail "dry-run install misbehaved"
fi

run bash "$INSTALL_SH" >/dev/null || fail "failed to reinstall plugin for uninstall coverage"

if run bash "$UNINSTALL_SH" >/dev/null && [ ! -d "$PLUGIN_DST" ] && \
        grep -Fqx "plugin uninstall tokenless" "$STUB_LOG"; then
    pass "uninstaller confirms through qwenpaw and removes the plugin directory"
else
    fail "uninstaller did not remove the plugin through qwenpaw"
fi

if run bash "$UNINSTALL_SH" >/dev/null; then
    pass "repeated uninstallation succeeds"
else
    fail "repeated uninstallation failed"
fi

run bash "$INSTALL_SH" >/dev/null || fail "failed to reinstall plugin for stale-bundle coverage"
printf 'plugin = "previous"\n' > "$PLUGIN_DST/plugin.py"
printf 'keep on upgrade\n' > "$PLUGIN_DST/user-data.txt"
if run env QWENPAW_STUB_FAIL_INSTALL=1 bash "$INSTALL_SH" >/dev/null 2>&1 || \
        [ "$(cat "$PLUGIN_DST/plugin.py")" != 'plugin = "previous"' ] || \
        [ "$(cat "$PLUGIN_DST/user-data.txt")" != 'keep on upgrade' ]; then
    fail "a failed staging install changed the previous plugin"
else
    pass "a failed staging install leaves the previous plugin in place"
fi
calls_before="$(wc -l < "$STUB_LOG")"
if run bash "$INSTALL_SH" >"$SANDBOX/upgrade.out" 2>&1; then
    backup="$(sed -n 's/^Preserving the existing plugin at //p' "$SANDBOX/upgrade.out")"
    if [ "$(cat "$backup/user-data.txt" 2>/dev/null)" = 'keep on upgrade' ] && \
            [ "$(cat "$backup/plugin.py" 2>/dev/null)" = 'plugin = "previous"' ] && \
            [ "$(cat "$backup/.tokenless-owner" 2>/dev/null)" = 'anolisa:qwenpaw:1' ] && \
            [ ! -e "$(dirname "$backup")/plugin.json" ] && \
            cmp -s "$ADAPTER_DIR/qwenpaw/plugin.py" "$PLUGIN_DST/plugin.py" && \
            [ "$(wc -l < "$STUB_LOG")" -gt "$calls_before" ]; then
        pass "owned upgrade publishes a new bundle and keeps the complete old directory in a hidden backup"
    else
        fail "owned upgrade did not retain the complete previous bundle"
    fi
else
    fail "owned upgrade failed"
fi
cp "$ADAPTER_DIR/qwenpaw/plugin.py" "$PLUGIN_DST/plugin.py"
run bash "$UNINSTALL_SH" >/dev/null || fail "failed to uninstall plugin before working-directory coverage"

# A same-ID plugin, a modified managed bundle, regular files and symlinks are
# never ownership evidence. Refuse them before invoking the QwenPaw CLI.
mkdir -p "$PLUGIN_DST"
printf '{"id":"tokenless","name":"foreign"}\n' > "$PLUGIN_DST/plugin.json"
printf 'do not delete\n' > "$PLUGIN_DST/user-data.txt"
calls_before="$(wc -l < "$STUB_LOG")"
if run bash "$INSTALL_SH" >"$SANDBOX/foreign.out" 2>&1 || \
        [ "$(cat "$PLUGIN_DST/user-data.txt")" != 'do not delete' ] || \
        [ "$(wc -l < "$STUB_LOG")" -ne "$calls_before" ] || \
        ! grep -q 'left unchanged' "$SANDBOX/foreign.out"; then
    fail "installer did not preserve the foreign plugin and report the conflict"
else
    pass "installer refuses an existing foreign plugin without calling QwenPaw"
fi
rm -rf "$PLUGIN_DST"

# Force permits a deliberate replacement of an unowned directory, but still
# retains every old file and never follows a symlink.
mkdir -p "$PLUGIN_DST"
printf 'foreign manifest\n' > "$PLUGIN_DST/plugin.json"
printf 'foreign data\n' > "$PLUGIN_DST/user-data.txt"
if run env ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 bash "$INSTALL_SH" >"$SANDBOX/forced.out" 2>&1; then
    backup="$(sed -n 's/^Preserving the existing plugin at //p' "$SANDBOX/forced.out")"
    if [ "$(cat "$backup/user-data.txt" 2>/dev/null)" = 'foreign data' ] && \
            [ "$(cat "$backup/plugin.json" 2>/dev/null)" = 'foreign manifest' ] && \
            cmp -s "$ADAPTER_DIR/qwenpaw/plugin.py" "$PLUGIN_DST/plugin.py"; then
        pass "explicit force backs up an unowned directory before installation"
    else
        fail "forced installation lost foreign files"
    fi
else
    fail "forced installation refused an unowned real directory"
fi
rm -rf "$PLUGIN_DST"

mkdir -p "$PLUGIN_DST"
printf 'foreign plugin\n' > "$PLUGIN_DST/plugin.json"
printf 'anolisa:qwenpaw:1\n' > "$SANDBOX/foreign-marker"
ln -s "$SANDBOX/foreign-marker" "$PLUGIN_DST/.tokenless-owner"
if run bash "$INSTALL_SH" >/dev/null 2>&1 || [ ! -L "$PLUGIN_DST/.tokenless-owner" ]; then
    fail "a symlinked ownership marker was treated as proof of ownership"
else
    pass "a symlinked ownership marker cannot authorize an upgrade"
fi
rm -rf "$PLUGIN_DST"

mkdir -p "$PLUGIN_DST"
if run bash "$INSTALL_SH" >/dev/null 2>&1 && [ -f "$PLUGIN_DST/plugin.json" ]; then
    pass "an empty destination can be safely installed"
else
    fail "an empty destination blocked installation"
fi
rm -rf "$PLUGIN_DST"
FOREIGN_DIR="$SANDBOX/foreign-plugin"
mkdir -p "$FOREIGN_DIR"
printf 'outside data\n' > "$FOREIGN_DIR/user-data.txt"
ln -s "$FOREIGN_DIR" "$PLUGIN_DST"
if run bash "$INSTALL_SH" >/dev/null 2>&1 || [ ! -L "$PLUGIN_DST" ] || \
        [ "$(cat "$FOREIGN_DIR/user-data.txt")" != 'outside data' ]; then
    fail "installer did not preserve an existing symlink and its target"
else
    pass "installer refuses a symlink without modifying its target"
fi
if run env ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 bash "$INSTALL_SH" >/dev/null 2>&1 || \
        [ ! -L "$PLUGIN_DST" ] || [ "$(cat "$FOREIGN_DIR/user-data.txt")" != 'outside data' ]; then
    fail "force followed or replaced a destination symlink"
else
    pass "force still refuses a destination symlink"
fi
rm "$PLUGIN_DST"
ln -s "$SANDBOX/missing-target" "$PLUGIN_DST"
if run bash "$INSTALL_SH" >/dev/null 2>&1 || [ ! -L "$PLUGIN_DST" ]; then
    fail "installer did not preserve a dangling symlink"
else
    pass "installer refuses a dangling symlink"
fi
rm "$PLUGIN_DST"
printf 'existing file\n' > "$PLUGIN_DST"
if run bash "$INSTALL_SH" >/dev/null 2>&1 || [ "$(cat "$PLUGIN_DST")" != 'existing file' ]; then
    fail "installer did not preserve an existing regular file"
else
    pass "installer refuses an existing regular file"
fi
rm "$PLUGIN_DST"

if run env QWENPAW_STUB_RACE_DEST="$PLUGIN_DST" bash "$INSTALL_SH" >"$SANDBOX/race.out" 2>&1 || \
        [ "$(cat "$PLUGIN_DST/user-data.txt")" != 'concurrent user data' ] || \
        ! grep -q 'appeared during installation' "$SANDBOX/race.out"; then
    fail "installer overwrote a destination created during installation"
else
    pass "exclusive publication preserves a concurrently created directory"
fi
if compgen -G "$(dirname "$PLUGIN_DST")/.anolisa-tokenless.*" >/dev/null; then
    fail "failed publication left its temporary profile behind"
else
    pass "failed publication cleans up the temporary profile"
fi
rm -rf "$PLUGIN_DST"
if run env QWENPAW_STUB_RACE_DEST="$PLUGIN_DST" QWENPAW_STUB_RACE_SYMLINK=1 \
        QWENPAW_STUB_RACE_LINK="$SANDBOX/missing-race-target" bash "$INSTALL_SH" >"$SANDBOX/race-link.out" 2>&1 || \
        [ ! -L "$PLUGIN_DST" ] || ! grep -q 'appeared during installation' "$SANDBOX/race-link.out"; then
    fail "installer did not preserve a concurrently created dangling symlink"
else
    pass "exclusive publication preserves a concurrently created dangling symlink"
fi
rm "$PLUGIN_DST"

# A normal interruption cleans up this process's temporary profile only.
for interrupt in INT TERM HUP; do
    if run env QWENPAW_STUB_INTERRUPT_PARENT="$interrupt" bash "$INSTALL_SH" >/dev/null 2>&1 || \
            [ -e "$PLUGIN_DST" ] || \
            compgen -G "$(dirname "$PLUGIN_DST")/.anolisa-tokenless.*" >/dev/null; then
        fail "$interrupt did not clean up the isolated profile"
    else
        pass "$interrupt cleans up the isolated profile without publishing"
    fi
done

# A directory replaced while the new bundle is prepared must not be backed
# up or overwritten as if it were the originally inspected directory.
run bash "$INSTALL_SH" >/dev/null || fail "failed to prepare owned plugin for replacement race"
printf 'original data\n' > "$PLUGIN_DST/user-data.txt"
printf 'old version\n' > "$PLUGIN_DST/plugin.py"
if run env QWENPAW_STUB_REPLACE_DEST="$PLUGIN_DST" bash "$INSTALL_SH" >"$SANDBOX/upgrade-race.out" 2>&1 || \
        [ "$(cat "$PLUGIN_DST/user-data.txt")" != 'replacement during staging' ] || \
        [ "$(cat "$PLUGIN_DST.old/user-data.txt")" != 'original data' ] || \
        ! grep -q 'changed during installation' "$SANDBOX/upgrade-race.out"; then
    fail "upgrade did not preserve a concurrently replaced plugin directory"
else
    pass "upgrade refuses a directory replaced during staging"
fi
rm -rf "$PLUGIN_DST" "$PLUGIN_DST.old"

# Inject failures at actual native rename calls. These cases distinguish a
# recoverable publication failure from a concurrent claimant of the target.
if [ "$(uname -s)" = Linux ]; then
    UPGRADE_FAULT_DIR="$SANDBOX/upgrade-fault"
    mkdir -p "$UPGRADE_FAULT_DIR"
    cat > "$UPGRADE_FAULT_DIR/sitecustomize.py" <<'PY'
import ctypes
import errno
import os
import signal

original = ctypes.CDLL
calls = 0


class Rename:
    def __init__(self, real):
        self.real = real
        self.argtypes = None

    def __call__(self, *args):
        global calls
        calls += 1
        mode = os.environ.get("QWEN_TEST_RENAME_FAULT")
        if calls == 1 and mode == "backup_collision":
            path = os.fsdecode(args[3])
            os.mkdir(path)
            with open(os.path.join(path, "other.txt"), "w") as handle:
                handle.write("other backup")
        if calls == 2 and mode == "publish_race":
            path = os.fsdecode(args[3])
            os.mkdir(path)
            with open(os.path.join(path, "user-data.txt"), "w") as handle:
                handle.write("concurrent claim")
        if calls == 2 and mode == "publish_error":
            ctypes.set_errno(errno.EIO)
            return -1
        if calls == 1 and mode == "interrupt_after_backup":
            result = self.real(*args)
            if result == 0:
                os.kill(os.getpid(), signal.SIGTERM)
            return result
        return self.real(*args)


class Library:
    def __init__(self, library):
        self.library = library
        self.renameat2 = Rename(library.renameat2)

    def __getattr__(self, name):
        return getattr(self.library, name)


ctypes.CDLL = lambda *args, **kwargs: Library(original(*args, **kwargs))
PY
    for mode in backup_collision publish_error publish_race interrupt_after_backup; do
        run bash "$INSTALL_SH" >/dev/null || fail "failed to prepare plugin for $mode"
        printf 'old version\n' > "$PLUGIN_DST/plugin.py"
        printf 'important old data\n' > "$PLUGIN_DST/user-data.txt"
        if run env PYTHONPATH="$UPGRADE_FAULT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
                QWEN_TEST_RENAME_FAULT="$mode" bash "$INSTALL_SH" >"$SANDBOX/$mode.out" 2>&1; then
            fail "$mode unexpectedly succeeded"
        else
            backup="$(sed -n 's/^Preserving the existing plugin at //p' "$SANDBOX/$mode.out")"
            case "$mode" in
                backup_collision)
                    if [ "$(cat "$PLUGIN_DST/user-data.txt")" = 'important old data' ] && \
                            [ "$(cat "$backup/other.txt")" = 'other backup' ]; then
                        pass "a backup collision preserves both existing directories"
                    else
                        fail "backup collision lost or moved existing data"
                    fi
                    ;;
                publish_error|interrupt_after_backup)
                    if [ "$(cat "$PLUGIN_DST/user-data.txt")" = 'important old data' ] && \
                            grep -q 'Previous plugin restored' "$SANDBOX/$mode.out"; then
                        pass "$mode restores the previous plugin"
                    else
                        fail "publication failure did not restore the previous plugin"
                    fi
                    ;;
                publish_race)
                    if [ "$(cat "$PLUGIN_DST/user-data.txt")" = 'concurrent claim' ] && \
                            [ "$(cat "$backup/user-data.txt")" = 'important old data' ] && \
                            grep -q 'remains at' "$SANDBOX/$mode.out"; then
                        pass "a concurrent claimant and the previous plugin are both preserved"
                    else
                        fail "publication race lost a concurrent claimant or its backup"
                    fi
                    ;;
            esac
        fi
        rm -rf "$PLUGIN_DST"
    done
fi

# Exercise the macOS branch on Linux with the real Linux exclusive rename
# standing in for renamex_np, and verify that the helper requests RENAME_EXCL.
if [ "$(uname -s)" = Linux ]; then
    DARWIN_DIR="$SANDBOX/darwin-rename"
    DARWIN_LOG="$SANDBOX/darwin-rename.log"
    mkdir -p "$DARWIN_DIR"
    cat > "$DARWIN_DIR/sitecustomize.py" <<'PY'
import ctypes
import os
import sys

original = ctypes.CDLL
sys.platform = "darwin"


class Rename:
    def __init__(self, real):
        self.real = real
        self.argtypes = None

    def __call__(self, source, target, flags):
        with open(os.environ["QWEN_TEST_DARWIN_LOG"], "a") as handle:
            handle.write(f"{flags}\n")
        assert flags == 4
        return self.real(-100, source, -100, target, 1)


class Library:
    def __init__(self, library):
        self.renamex_np = Rename(library.renameat2)


ctypes.CDLL = lambda *args, **kwargs: Library(original(*args, **kwargs))
PY
    if run env PYTHONPATH="$DARWIN_DIR${PYTHONPATH:+:$PYTHONPATH}" QWEN_TEST_DARWIN_LOG="$DARWIN_LOG" \
            bash "$INSTALL_SH" >/dev/null 2>&1; then
        printf 'old plugin\n' > "$PLUGIN_DST/plugin.py"
        if run env PYTHONPATH="$DARWIN_DIR${PYTHONPATH:+:$PYTHONPATH}" QWEN_TEST_DARWIN_LOG="$DARWIN_LOG" \
                bash "$INSTALL_SH" >/dev/null 2>&1 && \
                [ "$(wc -l < "$DARWIN_LOG")" -eq 3 ] && \
                [ "$(grep -cx 4 "$DARWIN_LOG")" -eq 3 ]; then
            pass "Darwin publication and backup request RENAME_EXCL"
        else
            fail "Darwin exclusive rename upgrade failed"
        fi
    else
        fail "Darwin exclusive rename publication failed"
    fi
    rm -rf "$PLUGIN_DST"
fi

# Inject an unavailable native exclusive rename into the actual publication
# helper. The installer must fail closed instead of falling back to rename().
FAULT_DIR="$SANDBOX/rename-fault"
mkdir -p "$FAULT_DIR"
cat > "$FAULT_DIR/sitecustomize.py" <<'PY'
import ctypes
from types import SimpleNamespace

ctypes.CDLL = lambda *args, **kwargs: SimpleNamespace()
PY
if run env PYTHONPATH="$FAULT_DIR${PYTHONPATH:+:$PYTHONPATH}" bash "$INSTALL_SH" >"$SANDBOX/rename-fault.out" 2>&1 || \
        [ -e "$PLUGIN_DST" ] || [ -L "$PLUGIN_DST" ] || \
        ! grep -q 'libc exposes neither renameat2 nor syscall' "$SANDBOX/rename-fault.out"; then
    fail "installer did not fail closed when exclusive rename was unavailable"
else
    pass "installer fails closed when exclusive rename is unavailable"
fi

if [ "$(uname -s)/$(uname -m)" = Linux/x86_64 ] || [ "$(uname -s)/$(uname -m)" = Linux/aarch64 ]; then
    FALLBACK_DIR="$SANDBOX/rename-fallback"
    mkdir -p "$FALLBACK_DIR"
    cat > "$FALLBACK_DIR/sitecustomize.py" <<'PY'
import ctypes

original = ctypes.CDLL


class WithoutRenameAt2:
    def __init__(self, library):
        self.library = library

    def __getattr__(self, name):
        if name == "renameat2":
            raise AttributeError(name)
        return getattr(self.library, name)


ctypes.CDLL = lambda *args, **kwargs: WithoutRenameAt2(original(*args, **kwargs))
PY
    if run env PYTHONPATH="$FALLBACK_DIR${PYTHONPATH:+:$PYTHONPATH}" bash "$INSTALL_SH" >/dev/null 2>&1 && \
            [ -f "$PLUGIN_DST/plugin.json" ]; then
        pass "Linux uses the exclusive rename syscall when libc lacks its wrapper"
    else
        fail "Linux could not publish without the libc renameat2 wrapper"
    fi
    rm -rf "$PLUGIN_DST"
fi

PUBLISH_BIN="$SANDBOX/publish-bin"
mkdir -p "$PUBLISH_BIN"
cat > "$PUBLISH_BIN/python3" <<'STUBEOF'
#!/usr/bin/env bash
exit 0  # Simulate a helper that claims success without publishing.
STUBEOF
chmod +x "$PUBLISH_BIN/python3"
if run env PATH="$PUBLISH_BIN:$PATH" \
        bash "$INSTALL_SH" >"$SANDBOX/publish-fault.out" 2>&1 || \
        [ -e "$PLUGIN_DST" ] || ! grep -q 'Could not verify the published plugin' "$SANDBOX/publish-fault.out"; then
    fail "installer trusted a publication helper that did not publish"
else
    pass "installer checks that a successful helper actually published the bundle"
fi

COPAW_ENV_DIR="$SANDBOX/copaw-env"
if run env COPAW_WORKING_DIR="$COPAW_ENV_DIR" bash "$INSTALL_SH" >/dev/null && \
        [ -f "$COPAW_ENV_DIR/plugins/tokenless/plugin.json" ] && [ ! -d "$PLUGIN_DST" ]; then
    pass "installer honors COPAW_WORKING_DIR"
else
    fail "installer ignored COPAW_WORKING_DIR"
fi
if run env COPAW_WORKING_DIR="$COPAW_ENV_DIR" bash "$DETECT_SH" >/dev/null; then
    pass "detect honors COPAW_WORKING_DIR"
else
    fail "detect ignored COPAW_WORKING_DIR"
fi
if run env COPAW_WORKING_DIR="$COPAW_ENV_DIR" bash "$UNINSTALL_SH" >/dev/null && \
        [ ! -d "$COPAW_ENV_DIR/plugins/tokenless" ]; then
    pass "uninstaller honors COPAW_WORKING_DIR"
else
    fail "uninstaller ignored COPAW_WORKING_DIR"
fi

mkdir -p "$FAKE_HOME/.copaw"
if run bash "$INSTALL_SH" >/dev/null && \
        [ -f "$FAKE_HOME/.copaw/plugins/tokenless/plugin.json" ] && [ ! -d "$PLUGIN_DST" ]; then
    pass "installer uses a legacy ~/.copaw working directory"
else
    fail "installer ignored a legacy ~/.copaw working directory"
fi
if run bash "$DETECT_SH" >/dev/null; then
    pass "detect uses a legacy ~/.copaw working directory"
else
    fail "detect ignored a legacy ~/.copaw working directory"
fi
if run bash "$UNINSTALL_SH" >/dev/null && [ ! -d "$FAKE_HOME/.copaw/plugins/tokenless" ]; then
    pass "uninstaller uses a legacy ~/.copaw working directory"
else
    fail "uninstaller ignored a legacy ~/.copaw working directory"
fi
rm -rf "$FAKE_HOME/.copaw"

QP_ENV_DIR="$SANDBOX/qwenpaw-env"
if run env QWENPAW_WORKING_DIR="$QP_ENV_DIR" COPAW_WORKING_DIR="$COPAW_ENV_DIR" bash "$INSTALL_SH" >/dev/null && \
        [ -f "$QP_ENV_DIR/plugins/tokenless/plugin.json" ] && [ ! -d "$COPAW_ENV_DIR/plugins/tokenless" ]; then
    pass "QWENPAW_WORKING_DIR takes precedence over COPAW_WORKING_DIR"
else
    fail "COPAW_WORKING_DIR overrode QWENPAW_WORKING_DIR"
fi
run env QWENPAW_WORKING_DIR="$QP_ENV_DIR" bash "$UNINSTALL_SH" >/dev/null || fail "failed to uninstall plugin from QWENPAW_WORKING_DIR"
mkdir -p "$FAKE_HOME/.copaw"
if run env QWENPAW_WORKING_DIR="$QP_ENV_DIR" bash "$INSTALL_SH" >/dev/null && \
        [ -f "$QP_ENV_DIR/plugins/tokenless/plugin.json" ] && [ ! -d "$FAKE_HOME/.copaw/plugins/tokenless" ]; then
    pass "QWENPAW_WORKING_DIR takes precedence over a legacy ~/.copaw"
else
    fail "a legacy ~/.copaw overrode QWENPAW_WORKING_DIR"
fi
run env QWENPAW_WORKING_DIR="$QP_ENV_DIR" bash "$UNINSTALL_SH" >/dev/null || fail "failed to uninstall plugin from QWENPAW_WORKING_DIR"
rm -rf "$FAKE_HOME/.copaw"

# ~/.copaw appearing after installation must not hide the plugin in ~/.qwenpaw.
run bash "$INSTALL_SH" >/dev/null || fail "failed to reinstall plugin for working-directory drift coverage"
mkdir -p "$FAKE_HOME/.copaw"
run bash "$DETECT_SH" >"$SANDBOX/detect-drift.out" 2>&1
if grep -q "installed ($PLUGIN_DST)" "$SANDBOX/detect-drift.out"; then
    pass "detect finds the plugin in ~/.qwenpaw after ~/.copaw appears"
else
    fail "detect lost the plugin in ~/.qwenpaw after ~/.copaw appeared"
fi
if run bash "$UNINSTALL_SH" >/dev/null && [ ! -d "$PLUGIN_DST" ] && \
        [ "$(grep '^WORKING_DIR=' "$STUB_LOG" | tail -n1)" = "WORKING_DIR=$FAKE_HOME/.qwenpaw" ]; then
    pass "uninstaller removes the plugin from ~/.qwenpaw after ~/.copaw appears"
else
    fail "uninstaller missed the plugin in ~/.qwenpaw after ~/.copaw appeared"
fi
run bash "$UNINSTALL_SH" >"$SANDBOX/uninstall-empty.out"
if [ "$?" -eq 0 ] && grep -q 'no tokenless plugin is installed' "$SANDBOX/uninstall-empty.out"; then
    pass "uninstaller reports where it looked when nothing is installed"
else
    fail "uninstaller claimed success although nothing was installed"
fi
rm -rf "$FAKE_HOME/.copaw"

run bash "$INSTALL_SH" >/dev/null || fail "failed to reinstall plugin for stale-detect coverage"
printf 'plugin = "previous"\n' > "$PLUGIN_DST/plugin.py"
run bash "$DETECT_SH" >"$SANDBOX/detect-stale.out" 2>&1
if [ "$?" -eq 1 ] && grep -q 'stale (' "$SANDBOX/detect-stale.out"; then
    pass "detect reports an installed bundle that differs from the source as stale"
else
    fail "detect did not report the stale bundle"
fi
cp "$ADAPTER_DIR/qwenpaw/plugin.py" "$PLUGIN_DST/plugin.py"
run bash "$UNINSTALL_SH" >/dev/null || fail "failed to uninstall plugin after stale-detect coverage"

run bash "$INSTALL_SH" >/dev/null || fail "failed to reinstall plugin for uninstall-failure coverage"
if run env QWENPAW_STUB_FAIL_UNINSTALL=1 bash "$UNINSTALL_SH" >/dev/null 2>&1; then
    fail "uninstaller reported success although qwenpaw left the plugin installed"
else
    [ -f "$PLUGIN_DST/plugin.json" ] && pass "uninstaller fails and keeps the directory when qwenpaw does not unload the plugin" \
        || fail "uninstaller removed the directory although qwenpaw did not unload the plugin"
fi
run bash "$UNINSTALL_SH" >/dev/null || fail "failed to uninstall plugin after uninstall-failure coverage"

run bash "$INSTALL_SH" >/dev/null || fail "failed to install plugin for CLI leftover coverage"
if run env QWENPAW_STUB_UNINSTALL_MODE=leftovers bash "$UNINSTALL_SH" >/dev/null 2>&1 && \
        [ ! -e "$PLUGIN_DST" ]; then
    pass "uninstall clears leftovers after the CLI removed the owned manifest"
else
    fail "uninstall left an unregistered bundle behind"
fi

run bash "$INSTALL_SH" >/dev/null || fail "failed to install plugin for CLI replacement coverage"
if run env QWENPAW_STUB_UNINSTALL_MODE=replace bash "$UNINSTALL_SH" >"$SANDBOX/uninstall-replaced.out" 2>&1 || \
        ! grep -Fqx 'replacement files' "$PLUGIN_DST/user-notes.txt" || \
        ! grep -q 'replaced' "$SANDBOX/uninstall-replaced.out"; then
    fail "uninstall did not report and preserve the replacement directory"
else
    pass "uninstall preserves a directory replaced during CLI uninstall"
fi
rm -rf "$PLUGIN_DST" "${PLUGIN_DST%/*}/previous"

for cli in "$QWENPAW_STUB" "$SANDBOX/missing-qwenpaw"; do
    mkdir -p "$PLUGIN_DST"
    printf '{"id":"tokenless","author":"Local User"}\n' > "$PLUGIN_DST/plugin.json"
    printf 'user files\n' > "$PLUGIN_DST/user-notes.txt"
    cli_calls="$(wc -l < "$STUB_LOG")"
    if run env QWENPAW_BIN="$cli" bash "$UNINSTALL_SH" >/dev/null 2>&1 && \
            [ -f "$PLUGIN_DST/user-notes.txt" ] && [ "$(wc -l < "$STUB_LOG")" = "$cli_calls" ]; then
        pass "uninstall preserves a foreign same-name plugin with CLI path $cli"
    else
        fail "uninstall touched a foreign same-name plugin with CLI path $cli"
    fi
    rm -rf "$PLUGIN_DST"
done

cli_calls="$(wc -l < "$STUB_LOG")"
ln -s "$ADAPTER_DIR/qwenpaw" "$PLUGIN_DST"
if run env ANOLISA_DRY_RUN=1 QWENPAW_BIN="$SANDBOX/missing-qwenpaw" bash "$UNINSTALL_SH" >"$SANDBOX/uninstall-link-dry-run.out" && \
        grep -Fqx "DRY-RUN: rm -- $PLUGIN_DST" "$SANDBOX/uninstall-link-dry-run.out" && [ -L "$PLUGIN_DST" ]; then
    pass "dry-run previews unlinking the managed plugin and preserves the link"
else
    fail "dry-run did not preview unlinking the managed plugin"
fi
if run env QWENPAW_BIN="$SANDBOX/missing-qwenpaw" bash "$UNINSTALL_SH" >/dev/null && [ ! -L "$PLUGIN_DST" ] && \
        [ -f "$ADAPTER_DIR/qwenpaw/plugin.json" ] && [ "$(wc -l < "$STUB_LOG")" = "$cli_calls" ]; then
    pass "uninstall removes only the managed plugin symlink without invoking the CLI"
else
    fail "uninstall did not remove only the managed plugin symlink"
fi
rm -f "$PLUGIN_DST"

mkdir "$SANDBOX/foreign-plugin"
printf '{"id":"tokenless","author":"Local User"}\n' > "$SANDBOX/foreign-plugin/plugin.json"
ln -s "$SANDBOX/foreign-plugin" "$PLUGIN_DST"
if run bash "$UNINSTALL_SH" >/dev/null && [ -L "$PLUGIN_DST" ] && \
        [ -f "$PLUGIN_DST/plugin.json" ] && [ "$(wc -l < "$STUB_LOG")" = "$cli_calls" ]; then
    pass "uninstall preserves a symlink to a foreign plugin"
else
    fail "uninstall touched a symlink to a foreign plugin"
fi
rm -f "$PLUGIN_DST"
ln -s "$SANDBOX/missing-plugin" "$PLUGIN_DST"
if run bash "$UNINSTALL_SH" >"$SANDBOX/uninstall-broken-link.out" 2>&1 || \
        ! [ -L "$PLUGIN_DST" ] || ! grep -q 'does not resolve to a directory' "$SANDBOX/uninstall-broken-link.out"; then
    fail "uninstall did not report and preserve a broken plugin symlink"
else
    pass "uninstall reports a broken plugin symlink and leaves it in place"
fi
rm -f "$PLUGIN_DST"

mkdir -p "$PLUGIN_DST"
if run bash "$UNINSTALL_SH" >"$SANDBOX/uninstall-no-manifest.out" 2>&1 || \
        ! [ -d "$PLUGIN_DST" ] || ! grep -q 'manifest is missing' "$SANDBOX/uninstall-no-manifest.out"; then
    fail "uninstall did not report the missing manifest and preserve the directory"
else
    pass "uninstall names the missing manifest and preserves the directory"
fi
ln -s "$ADAPTER_DIR/qwenpaw/plugin.json" "$PLUGIN_DST/plugin.json"
if run bash "$UNINSTALL_SH" >"$SANDBOX/uninstall-manifest-link.out" 2>&1 || \
        ! [ -L "$PLUGIN_DST/plugin.json" ] || ! grep -q 'manifest is a symlink' "$SANDBOX/uninstall-manifest-link.out"; then
    fail "uninstall did not report and preserve the symlinked manifest"
else
    pass "uninstall reports and preserves a symlinked plugin manifest"
fi
rm -f "$PLUGIN_DST/plugin.json"

mkdir -p "$PLUGIN_DST"
printf '{invalid json\n' > "$PLUGIN_DST/plugin.json"
if run env QWENPAW_BIN="$SANDBOX/missing-qwenpaw" bash "$UNINSTALL_SH" >/dev/null 2>&1 || \
        [ ! -f "$PLUGIN_DST/plugin.json" ]; then
    fail "uninstall did not preserve the bundle with an unreadable identity"
else
    pass "uninstall preserves the bundle when its identity cannot be verified"
fi
rm -rf "$PLUGIN_DST"

run bash "$INSTALL_SH" >/dev/null || fail "failed to install plugin for missing-interpreter coverage"
if run env QWENPAW_PYTHON="$SANDBOX/missing-python" bash "$UNINSTALL_SH" >"$SANDBOX/uninstall-no-python.out" 2>&1 || \
        ! [ -f "$PLUGIN_DST/plugin.json" ] || ! grep -q 'Set QWENPAW_PYTHON' "$SANDBOX/uninstall-no-python.out"; then
    fail "uninstall did not report the unavailable interpreter and preserve the plugin"
else
    pass "uninstall reports how to configure an unavailable interpreter and preserves the plugin"
fi
run bash "$UNINSTALL_SH" >/dev/null || fail "failed to clean up after missing-interpreter coverage"

python="$(command -v python3)"
private_python="$SANDBOX/qwenpaw-python"
cat > "$private_python" <<PYTHON_STUB
#!/usr/bin/env bash
printf '%s\n' "\$1" >> "$SANDBOX/qwenpaw-python.log"
exec "$python" "\$@"
PYTHON_STUB
chmod +x "$private_python"
private_cli="$SANDBOX/private-qwenpaw"
printf '#!%s\n' "$private_python" > "$private_cli"
printf '%s\n' "print('❌ Failed to uninstall plugin: Cannot call rmtree on a symbolic link')" >> "$private_cli"
chmod +x "$private_cli"
ln -s "$ADAPTER_DIR/qwenpaw" "$PLUGIN_DST"
if run env QWENPAW_BIN="$private_cli" bash "$UNINSTALL_SH" >/dev/null && \
        [ ! -L "$PLUGIN_DST" ] && grep -Fxq -- '-I' "$SANDBOX/qwenpaw-python.log"; then
    pass "uninstall uses the Python interpreter from the QwenPaw CLI shebang"
else
    fail "uninstall did not use the QwenPaw CLI interpreter"
fi
rm -f "$PLUGIN_DST"

run bash "$INSTALL_SH" >/dev/null || fail "failed to install plugin for manual-uninstall coverage"
python3 -m py_compile "$PLUGIN_DST/plugin.py" || fail "failed to generate the QwenPaw backend cache"
if run env QWENPAW_BIN="$SANDBOX/missing-qwenpaw" bash "$UNINSTALL_SH" >/dev/null && \
        [ ! -d "$PLUGIN_DST" ]; then
    pass "manual uninstall removes a verified bundle with a generated Python cache"
else
    fail "manual uninstall did not remove the verified bundle with a Python cache"
fi

COMPONENT_UNINSTALL="$SCRIPT_DIR/../scripts/uninstall.sh"
make_qwenpaw_receipt() {
    receipt_adapters="$SANDBOX/$1/adapters"
    receipt="$SANDBOX/$1/install-receipt"
    mkdir -p "$receipt_adapters"
    cp -R "$ADAPTER_DIR/qwenpaw" "$receipt_adapters/"
    printf 'curl-installer:test\n' > "$receipt_adapters/.tokenless-owner"
    printf 'schema=3\ninstall_id=test\nadapters_dir=%s\nadapters_dir_owner=curl-installer:test\n' \
        "$receipt_adapters" > "$receipt"
}

make_qwenpaw_receipt derivative
cp -R "$ADAPTER_DIR/qwenpaw" "$PLUGIN_DST"
printf 'plugin = "manual derivative"\n' > "$PLUGIN_DST/plugin.py"
printf 'user notes\n' > "$PLUGIN_DST/user-notes.txt"
if run env QWENPAW_BIN="$SANDBOX/missing-qwenpaw" bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >"$SANDBOX/backend-derivative.out" 2>&1 || \
        ! grep -Fqx 'plugin = "manual derivative"' "$PLUGIN_DST/plugin.py" || \
        ! grep -Fqx 'user notes' "$PLUGIN_DST/user-notes.txt" || ! [ -f "$receipt" ] || ! [ -d "$receipt_adapters/qwenpaw" ]; then
    fail "receipt uninstall did not preserve the same-author derivative and retry state"
else
    pass "receipt uninstall preserves a backend derivative and retains the receipt for retry"
fi
rm -rf "$PLUGIN_DST"

make_qwenpaw_receipt frontend-derivative
cp -R "$ADAPTER_DIR/qwenpaw" "$PLUGIN_DST"
python3 - "$PLUGIN_DST/plugin.json" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
manifest = json.loads(path.read_text(encoding="utf-8"))
manifest["entry"]["frontend"] = "frontend/index.js"
path.write_text(json.dumps(manifest), encoding="utf-8")
PY
mkdir -p "$PLUGIN_DST/frontend"
printf 'export default {};\n' > "$PLUGIN_DST/frontend/index.js"
printf 'keep user notes\n' > "$PLUGIN_DST/user-notes.txt"
cp -R "$PLUGIN_DST" "$SANDBOX/frontend-before"
if run env QWENPAW_BIN="$SANDBOX/missing-qwenpaw" bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >"$SANDBOX/frontend-derivative.out" 2>&1 || \
        ! diff -r "$SANDBOX/frontend-before" "$PLUGIN_DST" || ! [ -f "$receipt" ] || \
        ! [ -f "$receipt_adapters/qwenpaw/scripts/uninstall.sh" ] || \
        ! grep -q 'Could not deregister the qwenpaw adapter' "$SANDBOX/frontend-derivative.out"; then
    fail "receipt uninstall did not preserve the frontend-only derivative and retry state"
else
    pass "receipt uninstall preserves a frontend-only derivative, its files and the receipt"
fi
rm -rf "$PLUGIN_DST"

# This offline fixture contains the unmodified adapters/qwenpaw directory from
# tokenless-0.9.7-linux-x86_64.tar.gz (release tokenless/v0.9.7, commit 8db1e2b9).
# Published tarball SHA-256: cb81354efb7ec214ef37ab3769c2c4bd26ecf7d144a8aade3414e39b89ecc8e7.
legacy="$SANDBOX/release-0.9.7"
mkdir "$legacy"
tar -xzf "$SCRIPT_DIR/fixtures/qwenpaw-0.9.7.tar.gz" -C "$legacy" || exit 1
make_qwenpaw_receipt older-release
if ! run env ANOLISA_ADAPTER_DIR="$legacy/adapters" QWENPAW_BIN="$QWENPAW_STUB" \
        bash "$legacy/adapters/qwenpaw/scripts/install.sh" >/dev/null ||
        ! grep -q '"version": "0.9.7"' "$PLUGIN_DST/plugin.json" ||
        ! cmp -s "$legacy/adapters/qwenpaw/plugin.py" "$PLUGIN_DST/plugin.py" ||
        cmp -s "$receipt_adapters/qwenpaw/plugin.py" "$PLUGIN_DST/plugin.py"; then
    fail "could not install the genuine 0.9.7 QwenPaw bundle with its historical backend"
fi
cli_calls="$(wc -l < "$STUB_LOG")"
if run env QWENPAW_BIN="$QWENPAW_STUB" bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >"$SANDBOX/older-release.out" 2>&1 || \
        ! diff -r "$legacy/adapters/qwenpaw" "$PLUGIN_DST" || ! [ -f "$receipt" ] || \
        ! [ -f "$receipt_adapters/qwenpaw/scripts/uninstall.sh" ] || \
        [ "$(wc -l < "$STUB_LOG")" != "$cli_calls" ] ||
        ! grep -q 're-run this uninstaller' "$SANDBOX/older-release.out"; then
    fail "receipt uninstall did not report uncertainty and preserve the genuine older bundle for retry"
elif ! printf 'y\n' | run env QWENPAW_WORKING_DIR="$FAKE_HOME/.qwenpaw" "$QWENPAW_STUB" plugin uninstall tokenless ||
        ! run bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >/dev/null ||
        [ -e "$PLUGIN_DST" ] || [ -e "$receipt" ] || [ -e "$receipt_adapters" ]; then
    fail "receipt uninstall could not be retried after confirmed removal of the older bundle"
else
    pass "receipt uninstall preserves the genuine older bundle on uncertainty and can be retried"
fi
rm -rf "$PLUGIN_DST"

make_qwenpaw_receipt loaded-link
ln -s "$receipt_adapters/qwenpaw" "$PLUGIN_DST"
loaded_marker="${PLUGIN_DST%/*}/tokenless.loaded"
printf 'loaded\n' > "$loaded_marker"
if run env QWENPAW_STUB_FAIL_UNINSTALL=1 bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >"$SANDBOX/live-refused.out" 2>&1 || \
        ! [ -L "$PLUGIN_DST" ] || ! [ -f "$loaded_marker" ] || ! [ -f "$receipt" ] || \
        ! [ -f "$receipt_adapters/qwenpaw/plugin.json" ] || ! grep -q 'Stop QwenPaw' "$SANDBOX/live-refused.out"; then
    fail "receipt uninstall did not retain a loaded link and its target when QwenPaw refused"
else
    pass "receipt uninstall keeps a loaded link, its target and the receipt on CLI refusal"
fi
if run env QWENPAW_STUB_UNINSTALL_MODE=live-link bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >/dev/null && \
        [ ! -L "$PLUGIN_DST" ] && [ ! -e "$loaded_marker" ] && [ ! -e "$receipt_adapters" ] && [ ! -e "$receipt" ]; then
    pass "retry unloads the live registration before removing the adapter tree and receipt"
else
    fail "retry did not unload the live registration"
fi
rm -f "$PLUGIN_DST" "$loaded_marker"

make_qwenpaw_receipt stopped-link
ln -s "$receipt_adapters/qwenpaw" "$PLUGIN_DST"
if run env QWENPAW_STUB_UNINSTALL_MODE=offline-link bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >/dev/null && \
        [ ! -L "$PLUGIN_DST" ] && [ ! -e "$receipt_adapters" ] && [ ! -e "$receipt" ]; then
    pass "receipt uninstall can unlink a stopped QwenPaw registration after the offline CLI rejects the link"
else
    fail "receipt uninstall left the offline registration behind"
fi
rm -f "$PLUGIN_DST"

make_qwenpaw_receipt leftover-retry
run bash "$INSTALL_SH" >/dev/null || fail "failed to install plugin for leftover retry coverage"
real_rm="$(command -v rm)"
cat > "$FAKE_HOME/.qwenpaw/bin/rm" <<'RM_STUB'
#!/usr/bin/env bash
if [[ "${!#}" == */.tokenless-uninstall.* ]]; then
    exit 1
fi
exec "$QWENPAW_TEST_RM" "$@"
RM_STUB
chmod +x "$FAKE_HOME/.qwenpaw/bin/rm"
if run env QWENPAW_TEST_RM="$real_rm" QWENPAW_STUB_UNINSTALL_MODE=leftovers \
        bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >"$SANDBOX/leftover-retry.out" 2>&1 || \
        [ -e "$PLUGIN_DST" ] || ! [ -f "$receipt" ] || ! grep -q 'Remove the remaining files' "$SANDBOX/leftover-retry.out"; then
    fail "receipt uninstall did not stage leftovers and preserve the receipt on cleanup failure"
else
    pass "a failed sweep leaves the leftovers outside the registered plugin path"
fi
"$real_rm" -- "$FAKE_HOME/.qwenpaw/bin/rm"
if run bash "$COMPONENT_UNINSTALL" --receipt "$receipt" >/dev/null && \
        [ ! -e "$receipt_adapters" ] && [ ! -e "$receipt" ]; then
    pass "receipt uninstall can be retried after the CLI removed the manifest and the sweep failed"
else
    fail "uninstall could not be retried after the failed sweep"
fi

# The stub CLI has a bash shebang, so the installer cannot find QwenPaw's
# Python and leaves the SDK unverified; QWENPAW_PYTHON plus a fake package
# exercises every verdict.
#
# The fixtures are copies of this tree's SDK, which is what a published wheel
# contains: sdk-ok provides every field the plugin declares, and sdk-stale is
# the published 0.8.4 wheel -- it exported every required class name and still
# had no PostToolRequest.command, so a name-level check passed it and the first
# tool call died with a TypeError.
SDK_PY_SRC="$SCRIPT_DIR/../python/tokenless/python/anolisa_tokenless"
# The SDK needs Python 3.11 (StrEnum). QWENPAW_PYTHON only stands in for
# QwenPaw's interpreter here, so pick one that can import the fixtures.
PYTHON3=""
for candidate in python3 python3.13 python3.12 python3.11; do
    command -v "$candidate" >/dev/null 2>&1 || continue
    if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        PYTHON3="$(command -v "$candidate")"
        break
    fi
done

# $1 = fixture root, $2 = reported version, $3 = 1 drops PostToolRequest.command
make_sdk_fixture() {
    mkdir -p "$1/anolisa_tokenless"
    cp "$SDK_PY_SRC/__init__.py" "$SDK_PY_SRC/sdk.py" "$SDK_PY_SRC/stats.py" \
        "$1/anolisa_tokenless/"
    cat > "$1/anolisa_tokenless/_native.py" <<NATIVE
"""Stand-in for the compiled extension: the guard only reads declarations."""

__version__ = "$2"


class TokenlessError(Exception):
    pass


class CompressionResult:
    pass


class TokenlessRuntime:
    pass


class _StatsQuery:
    pass


def _load_policy_config() -> str:
    return "{}"
NATIVE
    [ "${3:-0}" = "1" ] || return 0
    "$PYTHON3" - "$1/anolisa_tokenless/sdk.py" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
field = "    command: str | None = None\n"
assert text.count(field) == 1, "PostToolRequest.command moved; update this fixture"
path.write_text(text.replace(field, "", 1), encoding="utf-8")
PY
}

mkdir -p "$SANDBOX/sdk-old/anolisa_tokenless"
printf '__version__ = "0.0.0-old"\n' > "$SANDBOX/sdk-old/anolisa_tokenless/__init__.py"
run bash "$INSTALL_SH" >"$SANDBOX/install-sdk-unverified.out" 2>&1
if [ "$?" -eq 0 ] && grep -q 'import left unverified' "$SANDBOX/install-sdk-unverified.out"; then
    pass "installer reports an unverified SDK when the CLI has no Python shebang"
else
    fail "installer did not report the unverified SDK"
fi
if [ -z "$PYTHON3" ]; then
    echo "[SKIP] no Python 3.11+ on PATH; the SDK verdicts are not exercised"
else
    make_sdk_fixture "$SANDBOX/sdk-ok" "0.0.0-test"
    make_sdk_fixture "$SANDBOX/sdk-stale" "0.0.0-test" 1
    rm -rf "$PLUGIN_DST"
    if run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/sdk-old" bash "$INSTALL_SH" >/dev/null 2>&1 || \
            [ -e "$PLUGIN_DST" ] || [ -L "$PLUGIN_DST" ]; then
        fail "installer published a bundle with a rejected SDK"
    else
        pass "installer verifies the SDK before publishing a new bundle"
    fi
    run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/sdk-ok" bash "$INSTALL_SH" >"$SANDBOX/install-sdk-ok.out"
    if [ "$?" -eq 0 ] && grep -q 'anolisa_tokenless 0.0.0-test is importable' "$SANDBOX/install-sdk-ok.out"; then
        pass "installer verifies the SDK through QwenPaw's Python"
    else
        fail "installer did not verify the SDK through QwenPaw's Python"
    fi
    run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/sdk-stale" \
        bash "$INSTALL_SH" >"$SANDBOX/install-sdk-stale.out" 2>&1
    if [ "$?" -ne 0 ] && grep -q 'PostToolRequest.command' "$SANDBOX/install-sdk-stale.out"; then
        pass "installer rejects a wheel that lacks a field the plugin passes"
    else
        fail "installer accepted a wheel whose PostToolRequest has no command field"
    fi
    if run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/sdk-old" bash "$INSTALL_SH" >/dev/null 2>&1; then
        fail "installer accepted a wheel without the required SDK surface"
    else
        pass "installer fails when the installed SDK predates the plugin"
    fi
    if run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/emptybin" bash "$INSTALL_SH" >/dev/null 2>&1; then
        fail "installer accepted a QwenPaw environment without anolisa_tokenless"
    else
        pass "installer fails when anolisa_tokenless is not importable"
    fi
    # The verdict comes from the bundle's plugin.py, which the installer loads
    # with AgentScope stubbed out. A bundle that cannot be loaded is no verdict:
    # the installer must say so and still install, leaving the refusal to the
    # plugin's own registration check.
    cp "$ADAPTER_DIR/qwenpaw/plugin.py" "$SANDBOX/plugin.py.orig"
    printf 'import definitely_not_installed\n' > "$ADAPTER_DIR/qwenpaw/plugin.py"
    rm -rf "$PLUGIN_DST"
    run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/sdk-ok" \
        bash "$INSTALL_SH" >"$SANDBOX/install-unloadable.out" 2>&1
    if [ "$?" -eq 0 ] && grep -q 'could not check the SDK surface' "$SANDBOX/install-unloadable.out"; then
        pass "installer reports an unverifiable bundle and still installs it"
    else
        fail "installer did not report the bundle it could not introspect"
    fi
    cp "$SANDBOX/plugin.py.orig" "$ADAPTER_DIR/qwenpaw/plugin.py"
    # The case above installed the broken bundle, so put the real one back.
    rm -rf "$PLUGIN_DST"
    run bash "$INSTALL_SH" >/dev/null \
        || fail "failed to reinstall plugin after unverifiable-bundle coverage"
    run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/sdk-old" bash "$DETECT_SH" >"$SANDBOX/detect-old.out" 2>&1
    if [ "$?" -eq 1 ] && grep -q 'unusable' "$SANDBOX/detect-old.out"; then
        pass "detect reports an SDK that predates the plugin as not ready"
    else
        fail "detect did not report the outdated SDK"
    fi
    run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/sdk-stale" \
        bash "$DETECT_SH" >"$SANDBOX/detect-stale.out" 2>&1
    if [ "$?" -eq 1 ] && grep -q 'PostToolRequest.command' "$SANDBOX/detect-stale.out"; then
        pass "detect reports a wheel that lacks a required field as not ready"
    else
        fail "detect did not report the stale wheel"
    fi
    run env QWENPAW_PYTHON="$PYTHON3" PYTHONPATH="$SANDBOX/sdk-ok" bash "$DETECT_SH" >"$SANDBOX/detect-sdk-ok.out"
    if [ "$?" -eq 0 ] && grep -q 'importable (0.0.0-test)' "$SANDBOX/detect-sdk-ok.out"; then
        pass "detect reports the importable SDK version"
    else
        fail "detect did not report the importable SDK version"
    fi
fi
run bash "$UNINSTALL_SH" >/dev/null || fail "failed to uninstall plugin after SDK coverage"

run env PATH="$SANDBOX/emptybin:/usr/bin:/bin" QWENPAW_HOME="$SANDBOX/nowhere" \
    bash "$INSTALL_SH" >"$SANDBOX/install-no-cli.out" 2>/dev/null
if [ "$?" -eq 0 ] && grep -q 'skipping plugin installation' "$SANDBOX/install-no-cli.out" && [ ! -d "$PLUGIN_DST" ]; then
    pass "installer skips without a qwenpaw CLI"
else
    fail "installer did not skip cleanly without a qwenpaw CLI"
fi

run env PATH="$SANDBOX/emptybin:/usr/bin:/bin" QWENPAW_HOME="$SANDBOX/nowhere" \
    bash "$DETECT_SH" >/dev/null 2>&1
if [ "$?" -eq 2 ]; then
    pass "detect reports missing prerequisites without a qwenpaw CLI"
else
    fail "detect did not report missing prerequisites without a qwenpaw CLI"
fi

# --- detect, install and uninstall without HOME -----------------------------
run_isolated() {
    env -i PATH=/usr/bin:/bin ANOLISA_ADAPTER_DIR="$ADAPTER_DIR" \
        ANOLISA_SKIP_WHEEL_PREFLIGHT=1 "$@"
}

# Older Bash treats an empty array as unset under nounset.
run_home_case() {
    local mode="$1"
    shift
    case "$mode" in
        unset) run_isolated "$@" ;;
        empty) run_isolated HOME= "$@" ;;
        relative) run_isolated HOME=./relative-home "$@" ;;
        *) return 2 ;;
    esac
}

for home in unset empty relative; do
    output="$SANDBOX/detect-home-$home.out"
    run_home_case "$home" QWENPAW_BIN="$SANDBOX/no-cli" bash "$DETECT_SH" >"$output" 2>&1
    if [ "$?" -eq 2 ] \
        && grep -q 'missing prerequisites' "$output" \
        && grep -q 'HOME is unset' "$output" \
        && ! grep -q 'unbound variable' "$output"; then
        pass "detect reports unresolved prerequisites with $home HOME"
    else
        fail "detect did not report unresolved prerequisites with $home HOME"
    fi

    output="$SANDBOX/install-no-cli-home-$home.out"
    if run_home_case "$home" QWENPAW_BIN="$SANDBOX/no-cli" bash "$INSTALL_SH" >"$output" 2>&1 \
        && grep -q 'skipping plugin installation' "$output" \
        && ! grep -Eq 'unbound variable|working directory is unresolved' "$output"; then
        pass "install skips an absent qwenpaw CLI with $home HOME"
    else
        fail "install did not skip an absent qwenpaw CLI with $home HOME"
    fi

    for operation in install uninstall; do
        output="$SANDBOX/$operation-home-$home.out"
        run_home_case "$home" ANOLISA_DRY_RUN=1 QWENPAW_BIN="$QWENPAW_STUB" \
            bash "$ADAPTER_DIR/qwenpaw/scripts/$operation.sh" >"$output" 2>&1
        if [ "$?" -eq 1 ] \
            && grep -q 'Set QWENPAW_WORKING_DIR, COPAW_WORKING_DIR' "$output" \
            && ! grep -Eq 'unbound variable|^DRY-RUN:' "$output"; then
            pass "$operation rejects an unresolved workspace with $home HOME"
        else
            fail "$operation did not safely reject an unresolved workspace with $home HOME"
        fi
    done
done

EXPLICIT_QWENPAW_HOME="$SANDBOX/qwenpaw-bin"
EXPLICIT_WORKING_DIR="$SANDBOX/explicit workspace"
mkdir -p "$EXPLICIT_QWENPAW_HOME/bin" "$EXPLICIT_WORKING_DIR/plugins/tokenless"
printf '#!/bin/sh\nexit 0\n' >"$EXPLICIT_QWENPAW_HOME/bin/qwenpaw"
chmod +x "$EXPLICIT_QWENPAW_HOME/bin/qwenpaw"
cp "$ADAPTER_DIR/qwenpaw/"{plugin.json,plugin.py,requirements.txt} \
    "$EXPLICIT_WORKING_DIR/plugins/tokenless/"

run_isolated QWENPAW_HOME="$EXPLICIT_QWENPAW_HOME/" bash "$DETECT_SH" \
    >"$SANDBOX/detect-cli-without-workspace.out" 2>&1
if [ "$?" -eq 2 ] \
    && grep -qF "present ($EXPLICIT_QWENPAW_HOME/bin/qwenpaw)" "$SANDBOX/detect-cli-without-workspace.out" \
    && grep -q 'missing prerequisites (qwenpaw working dir)' "$SANDBOX/detect-cli-without-workspace.out"; then
    pass "detect finds the explicit CLI and reports that its workspace is unresolved"
else
    fail "detect did not report the explicit CLI and missing workspace separately"
fi

for key in QWENPAW_WORKING_DIR COPAW_WORKING_DIR; do
    run_isolated QWENPAW_HOME="$EXPLICIT_QWENPAW_HOME" "$key=$EXPLICIT_WORKING_DIR" bash "$DETECT_SH" \
        >"$SANDBOX/detect-explicit-$key.out" 2>&1
    if [ "$?" -eq 0 ] \
        && grep -qF "installed ($EXPLICIT_WORKING_DIR/plugins/tokenless)" "$SANDBOX/detect-explicit-$key.out"; then
        pass "detect reports ready with explicit $key and no HOME"
    else
        fail "detect did not find the plugin with explicit $key and no HOME"
    fi

    workspace="$SANDBOX/$key workspace"
    log="$SANDBOX/$key-cli.log"
    args=("$key=$workspace" "QWENPAW_BIN=$QWENPAW_STUB" "QWENPAW_STUB_LOG=$log")
    if run_isolated "${args[@]}" bash "$INSTALL_SH" >"$SANDBOX/install-$key.out" 2>&1 \
        && [ -f "$workspace/plugins/tokenless/plugin.json" ] \
        && grep -Fq "WORKING_DIR=$workspace/plugins/.anolisa-tokenless." "$log" \
        && [ -f "$workspace/plugins/tokenless/.tokenless-owner" ]; then
        pass "install uses explicit $key with no HOME"
    else
        fail "install did not use explicit $key with no HOME"
    fi
    if run_isolated "${args[@]}" bash "$UNINSTALL_SH" >"$SANDBOX/uninstall-$key.out" 2>&1 \
        && [ ! -e "$workspace/plugins/tokenless" ] \
        && grep -Fqx 'plugin uninstall tokenless' "$log" \
        && grep -Fqx "WORKING_DIR=$workspace" "$log"; then
        pass "uninstall uses explicit $key with no HOME"
    else
        fail "uninstall did not use explicit $key with no HOME"
    fi
done

# --- wheel preflight -------------------------------------------------------
# The bundle pins anolisa_tokenless by GitHub Release URL. When the version
# bump lands before the matching release is published the asset 404s, and
# `qwenpaw plugin install` used to surface that as a bare pip HTTP error. The
# installer now probes the asset for this host first and names the missing tag.
case "$(uname -s)/$(uname -m)" in
    Linux/x86_64 | Linux/aarch64 | Darwin/arm64 | Darwin/x86_64) PREFLIGHT_PLATFORM=1 ;;
    *) PREFLIGHT_PLATFORM=0 ;;
esac

if [ "$PREFLIGHT_PLATFORM" -eq 0 ]; then
    echo "[SKIP] this platform has no pinned wheel line; preflight not exercised"
else
    PROBE_BIN="$SANDBOX/probebin"
    PY_BIN="$SANDBOX/pybin"
    MIN_BIN="$SANDBOX/minbin"
    PROBE_LOG="$SANDBOX/probe.log"
    # install.sh prepends `${QWENPAW_HOME:-$HOME/.qwenpaw}/bin:$HOME/.local/bin:
    # /usr/local/bin` ahead of whatever PATH this harness passes, so stubs on
    # that PATH alone lose to a real curl/python3 on the host (Homebrew puts
    # both in /usr/local/bin). The first two are sandboxed through HOME and
    # QWENPAW_HOME, so publish the stubs into $HOME/.local/bin as well: install.sh
    # puts that directory ahead of /usr/local/bin, which makes the stub win on
    # every host. Each case below also asserts which tool actually ran.
    SHADOW_BIN="$FAKE_HOME/.local/bin"
    mkdir -p "$PROBE_BIN" "$PY_BIN" "$MIN_BIN" "$SHADOW_BIN"

    # curl wins over python3 inside the installer, so the python3 branch needs
    # a PATH that carries the interpreter stub and the core tools but no curl.
    cat > "$PROBE_BIN/curl" <<'CURLEOF'
#!/usr/bin/env bash
printf '%s\n' "curl $*" >> "${PROBE_LOG:-/dev/null}"
# PROBE_STATUS=none models a probe that reports nothing at all, which is what a
# probe gives up with when it hits its deadline.
status="${PROBE_STATUS:-000}"
[ "$status" = "none" ] || printf '%s' "$status"
CURLEOF
    cat > "$PROBE_BIN/python3" <<'PYSTUBEOF'
#!/usr/bin/env bash
if [ -d "${2:-}" ] && [ "${2##*/}" = tokenless ]; then
    exec "$TEST_REAL_PYTHON3" "$@"
fi
cat > /dev/null
printf '%s\n' "python3 $*" >> "${PROBE_LOG:-/dev/null}"
printf '%s\n' "${PROBE_STATUS:-000}"
PYSTUBEOF
    chmod +x "$PROBE_BIN/curl" "$PROBE_BIN/python3"
    cp "$PROBE_BIN/python3" "$PY_BIN/python3"
    TEST_REAL_PYTHON3="$(command -v python3 2>/dev/null || true)"
    export TEST_REAL_PYTHON3
    for tool in bash cat cmp cp dirname env grep head mkdir mktemp rm sed uname; do
        tool_path="$(command -v "$tool" 2>/dev/null || true)"
        [ -n "$tool_path" ] && ln -sf "$tool_path" "$MIN_BIN/$tool"
    done

    # Empties the shadow directory. Guarded so an unset SHADOW_BIN can never turn
    # this into `rm -f /*`.
    clear_shadow() {
        [ -n "$SHADOW_BIN" ] && rm -f "$SHADOW_BIN"/* 2>/dev/null
        return 0
    }

    probe_case() {  # probe_case <status> [probe-bin]
        local probe_path="$MIN_BIN" stub
        clear_shadow
        if [ -n "${2:-}" ]; then
            probe_path="$2:$MIN_BIN"
            for stub in "$2"/*; do
                [ -f "$stub" ] && cp "$stub" "$SHADOW_BIN/${stub##*/}"
            done
        fi
        rm -rf "$PLUGIN_DST"
        : > "$STUB_LOG"
        rm -f "$PROBE_LOG"
        run_probe env PATH="$probe_path" PROBE_STATUS="$1" PROBE_LOG="$PROBE_LOG" \
            bash "$INSTALL_SH" >"$SANDBOX/preflight.out" 2>&1
        echo "$?"
    }

    # Proves the case really ran against the stub it set up: a host tool winning
    # the PATH would leave this log empty (or name the other tool) and the case
    # would fail instead of passing on a coincidental status.
    used_tool() {  # used_tool <curl|python3>
        [ -s "$PROBE_LOG" ] && head -n 1 "$PROBE_LOG" | grep -q "^$1 "
    }

    # /usr/local/bin is the one directory install.sh prepends that this suite
    # cannot shadow: the path is absolute and the suite must not need root.
    # Publishing stubs into $HOME/.local/bin beats it, so every case that needs a
    # probe tool is safe; a case that needs one *absent* cannot be faked there.
    # Ask the installer's own question instead of finding out through a red test
    # that quietly probed the real GitHub.
    host_probe_tool() {  # host_probe_tool <curl|curl-or-python3>
        local probe='command -v curl >/dev/null 2>&1'
        if [ "$1" = "curl-or-python3" ]; then
            probe="$probe || command -v python3 >/dev/null 2>&1"
        fi
        clear_shadow
        env PATH="$FAKE_HOME/.qwenpaw/bin:$SHADOW_BIN:/usr/local/bin:$MIN_BIN" \
            bash -c "$probe"
    }

    # Exercise both Mac hosts on Linux CI, including a CLI whose Python
    # interpreter cannot be verified after it copies the bundle.
    MACOS_PROBE_BIN="$SANDBOX/macos-probebin"
    mkdir -p "$MACOS_PROBE_BIN"
    cp "$PROBE_BIN/curl" "$MACOS_PROBE_BIN/curl"
    cp "$PROBE_BIN/python3" "$MACOS_PROBE_BIN/python3"
    cat > "$MACOS_PROBE_BIN/uname" <<'UNAMEEOF'
#!/usr/bin/env bash
case "$1" in
    -s) printf '%s\n' Darwin ;;
    -m) printf '%s\n' "$PROBE_ARCH" ;;
    *) exit 2 ;;
esac
UNAMEEOF
    chmod +x "$MACOS_PROBE_BIN/uname"
    for architecture in arm64 x86_64; do
        wheel_url="https://github.com/alibaba/anolisa/releases/download/tokenless/v0.0.0-test/"
        wheel_url+="anolisa_tokenless-0.0.0-test-cp311-abi3-macosx_11_0_${architecture}.whl"
        status="$(PROBE_ARCH="$architecture" probe_case 404 "$MACOS_PROBE_BIN")"
        if [ "$status" -eq 1 ] && used_tool curl &&
            [ "$(grep -Fc " $wheel_url" "$PROBE_LOG")" -eq 2 ] &&
            grep -Fq "$wheel_url" "$SANDBOX/preflight.out" &&
            [ ! -d "$PLUGIN_DST" ] && ! grep -q '^plugin install ' "$STUB_LOG"; then
            pass "Darwin/$architecture confirms a missing wheel before copying the bundle"
        else
            fail "Darwin/$architecture did not reject its missing wheel before installation (rc=$status)"
        fi

        status="$(PROBE_ARCH="$architecture" probe_case 200 "$MACOS_PROBE_BIN")"
        if [ "$status" -eq 0 ] && used_tool curl &&
            [ "$(grep -Fc " $wheel_url" "$PROBE_LOG")" -eq 1 ] &&
            [ -f "$PLUGIN_DST/plugin.json" ] &&
            grep -q '^plugin install ' "$STUB_LOG"; then
            pass "Darwin/$architecture installs after probing its available wheel"
        else
            fail "Darwin/$architecture did not probe its available wheel before installation (rc=$status)"
        fi
    done

    status="$(probe_case 404 "$PROBE_BIN")"
    if [ "$status" -ne 0 ] && used_tool curl &&
        grep -q 'wheel asset is unavailable (HTTP 404)' "$SANDBOX/preflight.out" &&
        grep -q 'tokenless/v0\.0\.0-test' "$SANDBOX/preflight.out" &&
        grep -q 'ANOLISA_SKIP_WHEEL_PREFLIGHT=1' "$SANDBOX/preflight.out"; then
        pass "installer names the missing wheel asset and its release tag instead of a bare pip 404"
    else
        fail "installer did not explain the missing wheel asset (rc=$status)"
    fi
    # A 404 on one asset URL proves only that the asset is undownloadable: the
    # publish workflow can leave an existing release with an incomplete asset
    # set. The message must offer both maintainer paths and must not assert that
    # the release itself is absent.
    # The two `.` wildcards stand for the backticks around the release tag.
    if ! grep -q 'does not exist' "$SANDBOX/preflight.out" &&
        grep -q 'push the .tokenless/v0\.0\.0-test. tag' "$SANDBOX/preflight.out" &&
        grep -q 'delete that release and re-run' "$SANDBOX/preflight.out"; then
        pass "installer reports an unavailable asset without claiming the release is missing"
    else
        fail "installer equated an asset 404 with a missing release"
    fi
    if [ ! -d "$PLUGIN_DST" ] && ! grep -q '^plugin install ' "$STUB_LOG"; then
        pass "installer fails before QwenPaw copies a bundle it cannot run"
    else
        fail "installer mutated QwenPaw state for an undownloadable wheel"
    fi

    status="$(probe_case 200 "$PROBE_BIN")"
    if [ "$status" -eq 0 ] && [ -f "$PLUGIN_DST/plugin.json" ] && used_tool curl; then
        pass "installer proceeds when the pinned wheel is published"
    else
        fail "installer blocked a published wheel (rc=$status)"
    fi

    status="$(probe_case 000 "$PROBE_BIN")"
    if [ "$status" -eq 0 ] && [ -f "$PLUGIN_DST/plugin.json" ] && used_tool curl; then
        pass "installer leaves the verdict to pip when the wheel host is unreachable"
    else
        fail "installer treated an unreachable wheel host as undownloadable (rc=$status)"
    fi

    status="$(probe_case 403 "$PROBE_BIN")"
    if [ "$status" -eq 0 ] && [ -f "$PLUGIN_DST/plugin.json" ] && used_tool curl &&
        grep -q 'Could not verify the SDK wheel' "$SANDBOX/preflight.out"; then
        pass "installer warns and proceeds on an inconclusive wheel probe"
    else
        fail "installer mishandled an inconclusive wheel probe (rc=$status)"
    fi

    # An empty answer is not a verdict either: this is what the python3 branch
    # reports once it hits its deadline, so the wheel has to go to pip.
    status="$(probe_case none "$PROBE_BIN")"
    if [ "$status" -eq 0 ] && [ -f "$PLUGIN_DST/plugin.json" ] && used_tool curl &&
        ! grep -q 'wheel asset is unavailable' "$SANDBOX/preflight.out"; then
        pass "installer leaves the verdict to pip when the probe reports no status"
    else
        fail "installer mishandled a probe that reported no status (rc=$status)"
    fi

    # This case needs curl to be *absent* so the installer falls back to python3.
    if host_probe_tool curl; then
        echo "[SKIP] a real curl in /usr/local/bin, which install.sh prepends ahead of any"
        echo "[SKIP] PATH this suite passes; the python3-only probe case is not exercised"
    else
        status="$(probe_case 404 "$PY_BIN")"
        if [ "$status" -ne 0 ] && used_tool python3 &&
            grep -q 'wheel asset is unavailable (HTTP 404)' "$SANDBOX/preflight.out"; then
            pass "installer probes the wheel through python3 when curl is absent"
        else
            fail "python3 wheel probe did not report the unavailable asset (rc=$status)"
        fi
    fi

    # This case needs both probe tools to be absent.
    if host_probe_tool curl-or-python3; then
        echo "[SKIP] a real curl/python3 in /usr/local/bin, which install.sh prepends and"
        echo "[SKIP] this suite cannot shadow; the no-probe-tool case is not exercised"
    else
        status="$(probe_case 404 "")"
        if [ "$status" -ne 0 ] && [ ! -e "$PLUGIN_DST" ] && [ ! -s "$PROBE_LOG" ] && \
                grep -q 'Python 3 is required' "$SANDBOX/preflight.out"; then
            pass "installer skips the probe and fails safely without Python 3"
        else
            fail "installer did not fail safely without Python 3 (rc=$status)"
        fi
    fi

    # --- python3 probe deadline ---------------------------------------------
    # urlopen's timeout bounds each socket operation, not the whole exchange, so a
    # server that dribbles response headers used to keep the python3 probe busy for
    # many multiples of ANOLISA_TOKENLESS_PROBE_TIMEOUT while curl --max-time gave
    # up on schedule. The shell stubs above cannot cover this: they print a status
    # without doing any I/O. Run the program install.sh actually ships against a
    # slow local server instead -- no external network, no stub in the way.
    REAL_PYTHON3="$(command -v python3 2>/dev/null || true)"
    if [ -z "$REAL_PYTHON3" ]; then
        echo "[SKIP] no python3 on PATH; the probe deadline is not exercised"
    else
        PROBE_PY="$SANDBOX/wheel_probe.py"
        # install.sh carries two `<<'PY'` heredocs; the probe is the one with
        # urlopen. Failing loudly here beats silently testing the wrong program.
        awk '/<<.*PY/{flag=1; buf=""; next}
             /^PY$/{if (flag && buf ~ /urlopen/) printf "%s", buf; flag=0; next}
             flag{buf=buf $0 ORS}' "$INSTALL_SH" > "$PROBE_PY"
        if ! grep -q 'urlopen' "$PROBE_PY"; then
            fail "could not extract the python3 wheel probe program from install.sh"
        else
            SLOW_PY="$SANDBOX/slow_response.py"
            cat > "$SLOW_PY" <<'SLOWEOF'
import socket
import sys
import time

port_file, interval, headers = sys.argv[1], float(sys.argv[2]), int(sys.argv[3])
listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", 0))
listener.listen(1)
listener.settimeout(30)  # never hold the suite hostage if no client shows up
with open(port_file, "w") as handle:
    handle.write(str(listener.getsockname()[1]))
try:
    connection, _ = listener.accept()
except socket.timeout:
    sys.exit(0)
connection.recv(65536)
connection.sendall(b"HTTP/1.1 200 OK\r\n")
for index in range(headers):
    time.sleep(interval)
    try:
        connection.sendall(b"X-Dribble-%d: x\r\n" % index)
    except OSError:
        break
try:
    connection.sendall(b"Content-Length: 0\r\n\r\n")
    connection.close()
except OSError:
    pass
SLOWEOF
            TIME_PY="$SANDBOX/time_probe.py"
            cat > "$TIME_PY" <<'TIMEEOF'
import subprocess
import sys
import time

out_path, program, url, timeout = sys.argv[1:5]
started = time.monotonic()
with open(out_path, "wb") as handle:
    subprocess.run([sys.executable, program, url, timeout], stdout=handle,
                   stderr=subprocess.DEVNULL)
print("%.2f" % (time.monotonic() - started))
TIMEEOF
            SLOW_PORT_FILE="$SANDBOX/slow_response.port"
            "$REAL_PYTHON3" "$SLOW_PY" "$SLOW_PORT_FILE" 0.5 12 &
            SLOW_PID=$!
            slow_port=""
            for _ in $(seq 1 50); do
                if [ -s "$SLOW_PORT_FILE" ]; then
                    slow_port="$(cat "$SLOW_PORT_FILE")"
                    break
                fi
                sleep 0.1
            done
            if [ -z "$slow_port" ]; then
                fail "the slow-response server never reported its port"
            else
                # Budget 1s against a server that keeps talking for 6s: a probe
                # that honours the deadline is back near 1s with no verdict, one
                # that does not rides the response to the end and reports 200.
                deadline_out="$SANDBOX/deadline.out"
                elapsed="$("$REAL_PYTHON3" "$TIME_PY" "$deadline_out" "$PROBE_PY" \
                    "http://127.0.0.1:${slow_port}/tokenless/v0.0.0-test/anolisa_tokenless-0.0.0-test-cp311-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl" 1)"
                if [ -n "$elapsed" ] && [ ! -s "$deadline_out" ] &&
                    awk -v value="$elapsed" 'BEGIN { exit !(value < 3) }'; then
                    pass "python3 probe stops at ANOLISA_TOKENLESS_PROBE_TIMEOUT on a slow response"
                else
                    fail "python3 probe outlived its deadline (elapsed=${elapsed:-?}s, verdict=$(cat "$deadline_out" 2>/dev/null))"
                fi
            fi
            kill "$SLOW_PID" 2>/dev/null || true
            wait "$SLOW_PID" 2>/dev/null || true
        fi
    fi

    rm -rf "$PLUGIN_DST"
    clear_shadow
    : > "$STUB_LOG"
    rm -f "$PROBE_LOG"
    if run env PATH="$PROBE_BIN:$MIN_BIN" PROBE_STATUS=404 PROBE_LOG="$PROBE_LOG" \
            bash "$INSTALL_SH" >/dev/null 2>&1 &&
        [ -f "$PLUGIN_DST/plugin.json" ] && [ ! -s "$PROBE_LOG" ]; then
        pass "ANOLISA_SKIP_WHEEL_PREFLIGHT=1 keeps an offline mirror installable"
    else
        fail "ANOLISA_SKIP_WHEEL_PREFLIGHT=1 did not bypass the probe"
    fi
    run bash "$UNINSTALL_SH" >/dev/null || fail "failed to uninstall after preflight coverage"
fi

echo ""
echo "QwenPaw adapter tests: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
