#!/usr/bin/env bash
# Verify direct and DESTDIR file installation without builds or activation.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d /tmp/tokenless-system-staging.XXXXXX)"
TMP="$(cd "$TMP" && pwd -P)"
trap 'rm -rf "$TMP"' EXIT

# Every install path must remain independent of compilers and host activation.
TRAPS="$TMP/install-traps"
mkdir "$TRAPS"
export DELIVERY_TEST_LOG="$TMP/unexpected-install-tools"
export DELIVERY_TEST_FIND="$(command -v find)"
for tool in node npm cargo rustup just systemctl chsh openclaw; do
    printf '%s\n' '#!/bin/sh' 'printf "%s\\n" "$0" >> "$DELIVERY_TEST_LOG"' 'exit 97' > "$TRAPS/$tool"
    chmod 0755 "$TRAPS/$tool"
done
cat > "$TRAPS/find" <<'FINDSCRIPT'
#!/bin/sh
for argument; do
    case "$argument" in /|//) echo 'ERROR: installer scanned the host root' >&2; exit 93;; esac
done
exec "$DELIVERY_TEST_FIND" "$@"
FINDSCRIPT
chmod 0755 "$TRAPS/find"
export PATH="$TRAPS:$PATH"

layout() {
    env -u AWPRJ -u PREFIX -u INSTALL_PROFILE make -s -C "$ROOT" layout "$@"
}
default_layout="$(layout INSTALL_PROFILE=system)"
grep -Fxq 'AWPRJ=anolisa' <<< "$default_layout"
grep -Fxq 'LIBEXECDIR=/usr/local/libexec/anolisa/tokenless' <<< "$default_layout"
grep -Fxq 'DATADIR=/usr/local/share/anolisa/tokenless' <<< "$default_layout"
grep -Fxq 'ADAPTERDIR=/usr/local/share/anolisa/adapters/tokenless' <<< "$default_layout"
grep -Fxq 'EXTENSIONDIR=/usr/local/share/anolisa/extensions/tokenless' <<< "$default_layout"
distribution_layout="$(layout INSTALL_PROFILE=system AWPRJ=vendor PREFIX=/opt/vendor/)"
grep -Fxq 'LIBEXECDIR=/opt/vendor/libexec/vendor/tokenless' <<< "$distribution_layout"
grep -Fxq 'ADAPTERDIR=/opt/vendor/share/vendor/adapters/tokenless' <<< "$distribution_layout"
grep -Fxq 'EXTENSIONDIR=/opt/vendor/share/vendor/extensions/tokenless' <<< "$distribution_layout"
data_override_layout="$(layout INSTALL_PROFILE=system AWPRJ=anolisa DATADIR=/custom/data)"
grep -Fxq 'ADAPTERDIR=/custom/data/adapters' <<< "$data_override_layout"
grep -Fxq 'EXTENSIONDIR=/custom/data/cosh-extension' <<< "$data_override_layout"
mkdir -p "$TMP/user-home"
user_layout="$(HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/xdg-data" layout INSTALL_PROFILE=user)"
grep -Fxq "PREFIX=$TMP/user-home/.local" <<< "$user_layout"
grep -Fxq "LIBEXECDIR=$TMP/user-home/.local/libexec/anolisa/tokenless" <<< "$user_layout"
grep -Fxq "DATADIR=$TMP/xdg-data/anolisa/tokenless" <<< "$user_layout"
fallback_layout="$(HOME="$TMP/user-home" XDG_DATA_HOME= layout INSTALL_PROFILE=user)"
grep -Fxq "DATADIR=$TMP/user-home/.local/share/anolisa/tokenless" <<< "$fallback_layout"
XDG_DATA_HOME=relative layout INSTALL_PROFILE=system PREFIX=/usr >/dev/null
if HOME="$TMP/user-home" XDG_DATA_HOME=relative layout INSTALL_PROFILE=user >/dev/null 2>&1; then
    printf 'ERROR: relative XDG data root accepted\n' >&2; exit 1
fi
for invalid in '../other' 'a/b' '.hidden'; do
    if layout AWPRJ="$invalid" >/dev/null 2>&1; then
        printf 'ERROR: invalid namespace accepted: %s\n' "$invalid" >&2; exit 1
    fi
done
if layout INSTALL_PROFILE=unsupported >/dev/null 2>&1 || layout ADAPTERDIR=relative >/dev/null 2>&1; then
    printf 'ERROR: unsupported system layout accepted\n' >&2; exit 1
fi

# Exercise both effective-UID defaults without changing the test process identity.
UID_TOOLS="$TMP/uid-tools"
mkdir "$UID_TOOLS"
export DELIVERY_TEST_ID="$(command -v id)"
cat > "$UID_TOOLS/id" <<'IDSCRIPT'
#!/bin/sh
if [ "$#" = 1 ] && [ "$1" = -u ]; then
    printf '%s\n' "$DELIVERY_TEST_UID"
else
    exec "$DELIVERY_TEST_ID" "$@"
fi
IDSCRIPT
chmod 0755 "$UID_TOOLS/id"
for uid in 0 1001; do
    detected="$(PATH="$UID_TOOLS:$PATH" DELIVERY_TEST_UID="$uid" HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/xdg-data" layout)"
    if [ "$uid" = 0 ]; then
        grep -Fxq 'INSTALL_PROFILE=system' <<< "$detected"
        grep -Fxq 'PREFIX=/usr/local' <<< "$detected"
        grep -Fxq 'DATADIR=/usr/local/share/anolisa/tokenless' <<< "$detected"
    else
        grep -Fxq 'INSTALL_PROFILE=user' <<< "$detected"
        grep -Fxq "PREFIX=$TMP/user-home/.local" <<< "$detected"
        grep -Fxq "DATADIR=$TMP/xdg-data/anolisa/tokenless" <<< "$detected"
    fi
    system_override="$(PATH="$UID_TOOLS:$PATH" DELIVERY_TEST_UID="$uid" XDG_DATA_HOME=relative layout INSTALL_PROFILE=system PREFIX=/usr)"
    grep -Fxq 'DATADIR=/usr/share/anolisa/tokenless' <<< "$system_override"
    user_override="$(PATH="$UID_TOOLS:$PATH" DELIVERY_TEST_UID="$uid" HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/xdg-data" layout INSTALL_PROFILE=user PREFIX=/opt/programs)"
    grep -Fxq 'PREFIX=/opt/programs' <<< "$user_override"
    grep -Fxq "DATADIR=$TMP/xdg-data/anolisa/tokenless" <<< "$user_override"
    direct_layout="$(env -u INSTALL_PROFILE -u PREFIX -u AWPRJ PATH="$UID_TOOLS:$PATH" DELIVERY_TEST_UID="$uid" HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/xdg-data" bash "$ROOT/packaging/install.sh" --print-layout)"
    test "$direct_layout" = "$detected"
done

# Most fixtures retain the independent layout explicitly; default-namespace
# cases below unset AWPRJ. System staging also ignores user XDG roots.
export INSTALL_PROFILE=system PREFIX=/usr AWPRJ=
SOURCE="$TMP/source"
ADAPTERS="$SOURCE/adapters/tokenless"
mkdir -p "$SOURCE" "$TMP/bin" "$ADAPTERS/common/hooks" "$ADAPTERS/common/commands" \
    "$ADAPTERS/openclaw/dist" "$ADAPTERS/openclaw/node_modules" "$ADAPTERS/dsh/dist" "$ADAPTERS/dsh/node_modules"
cp -R "$ROOT/packaging" "$SOURCE/packaging"
cp "$ROOT/Makefile" "$SOURCE/Makefile"
cp "$ROOT/Cargo.toml" "$SOURCE/Cargo.toml"
cp "$ROOT/LICENSE" "$SOURCE/LICENSE"
cp "$ROOT/adapters/tokenless/hook_dispatch.py" "$ADAPTERS/"
for host in cosh-ng copilot-shell unknown; do
    mkdir -p "$ADAPTERS/$host"
    cp "$ROOT/adapters/tokenless/$host/hook_adapter.py" "$ADAPTERS/$host/"
done
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/bin/tokenless"
chmod 0755 "$TMP/bin/tokenless"
for relative in manifest.json common/cosh-extension.json common/tool-ready-spec.json; do
    printf '{}\n' > "$ADAPTERS/$relative"
done
printf '%s\n' '{"component":"tokenless","version":"test","targets":{}}' > "$ADAPTERS/manifest.json"
printf 'export {};\n' > "$ADAPTERS/openclaw/dist/index.js"
printf 'export {};\n' > "$ADAPTERS/dsh/dist/index.js"
printf '#!/usr/bin/env bash\nexit 0\n' > "$ADAPTERS/common/tokenless-env-fix.sh"
printf 'print("fixture")\n' > "$ADAPTERS/common/hooks/rewrite_hook.py"
printf 'description="fixture"\n' > "$ADAPTERS/common/commands/tokenless-stats.toml"
printf '#!/usr/bin/env bash\nexit 0\n' > "$ADAPTERS/common/hooks/run-hook.sh"
mkdir -p "$ADAPTERS/claude-code/hooks" "$ADAPTERS/qwencode/hooks" "$ADAPTERS/qwenwork/hooks"
ln -s ../../common/hooks/run-hook.sh "$ADAPTERS/claude-code/hooks/run-hook.sh"
ln -s ../../common/hooks/run-hook.sh "$ADAPTERS/qwencode/hooks/run-hook.sh"
ln -s ../../common/hooks "$ADAPTERS/qwenwork/hooks/shared"
printf '{}\n' > "$ADAPTERS/openclaw/package-lock.json"
printf 'build template\n' > "$ADAPTERS/manifest.json.in"
# Exercise the included rules from an extracted, component-only source archive.
tar -cf "$TMP/source.tar" -C "$SOURCE" .
rm -rf "$SOURCE"
mkdir "$SOURCE"
tar -xf "$TMP/source.tar" -C "$SOURCE"
test -f "$SOURCE/packaging/anolisa/component.toml.in"
test -f "$SOURCE/Makefile"
test ! -e "$SOURCE/.anolisa"
make -s -C "$SOURCE" install \
    DESTDIR="$TMP/stage" BIN_DIR="$TMP/bin" PREFIX=/opt/vendor \
    BINDIR=/custom/bin LIBEXECDIR=/custom/runtime DATADIR=/custom/data \
    ADAPTERDIR=/custom/adapters EXTENSIONDIR=/custom/cosh-extension
test -x "$TMP/stage/custom/bin/tokenless"
# RTK is linked into tokenless, so no helper directory or rtk link is created.
test ! -e "$TMP/stage/custom/runtime"
test ! -e "$TMP/stage/custom/bin/rtk"
cmp "$SOURCE/LICENSE" "$TMP/stage/custom/data/LICENSE"
test -f "$TMP/stage/custom/adapters/openclaw/dist/index.js"
test -x "$TMP/stage/custom/cosh-extension/hooks/rewrite_hook.py"
test ! -e "$TMP/stage/custom/adapters/openclaw/node_modules"
test ! -e "$TMP/stage/custom/adapters/dsh/node_modules"
test ! -e "$TMP/stage/custom/adapters/openclaw/package-lock.json"
test ! -e "$TMP/stage/custom/adapters/manifest.json.in"
test ! -e "$SOURCE/target/packaging/anolisa/component.toml"
make -s -C "$SOURCE" generate-component-contract
test -f "$SOURCE/target/packaging/anolisa/component.toml"
test ! -e "$SOURCE/.anolisa"
make -s -C "$SOURCE" install \
    DESTDIR="$TMP/distribution" BIN_DIR="$TMP/bin" PREFIX=/opt/vendor AWPRJ=anolisa
test ! -e "$TMP/distribution/opt/vendor/libexec"
cmp "$SOURCE/LICENSE" "$TMP/distribution/opt/vendor/share/anolisa/tokenless/LICENSE"
test -f "$TMP/distribution/opt/vendor/share/anolisa/adapters/tokenless/manifest.json"
test -f "$TMP/distribution/opt/vendor/share/anolisa/extensions/tokenless/cosh-extension.json"
make -s -j4 -C "$SOURCE" install \
    DESTDIR="$TMP/parallel" BIN_DIR="$TMP/bin" PREFIX=/opt/vendor AWPRJ=parallel
test ! -e "$TMP/parallel/opt/vendor/bin/rtk"
test -f "$TMP/parallel/opt/vendor/share/parallel/adapters/tokenless/manifest.json"
test -f "$TMP/parallel/opt/vendor/share/parallel/extensions/tokenless/cosh-extension.json"
make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" PREFIX="$TMP/direct"
test -x "$TMP/direct/bin/tokenless"
test ! -e "$TMP/direct/bin/rtk"
test -f "$TMP/direct/share/tokenless/adapters/manifest.json"
test ! -L "$TMP/direct/share/tokenless/adapters/claude-code/hooks/run-hook.sh"
test ! -L "$TMP/direct/share/tokenless/adapters/qwenwork/hooks/shared"
# Reinstalling over an older release removes the rtk helper and the link it owned.
mkdir -p "$TMP/direct/libexec/tokenless"
printf '#!/bin/sh\nexit 0\n' > "$TMP/direct/libexec/tokenless/rtk"
chmod 0755 "$TMP/direct/libexec/tokenless/rtk"
ln -s "$TMP/direct/libexec/tokenless/rtk" "$TMP/direct/bin/rtk"
# The explicit old default still upgrades unmarked pre-namespace installs.
rm "$TMP/direct/share/tokenless/adapters/.tokenless-owner" "$TMP/direct/share/tokenless/cosh-extension/.tokenless-owner"
make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" PREFIX="$TMP/direct"
grep -Fxq source-install:tokenless "$TMP/direct/share/tokenless/adapters/.tokenless-owner"
test ! -L "$TMP/direct/bin/rtk"
test ! -e "$TMP/direct/libexec/tokenless"
# A role override must not claim an unmarked tree, even at the old default path.
mkdir -p "$TMP/legacy-override/share/tokenless/adapters"
printf 'keep\n' > "$TMP/legacy-override/share/tokenless/adapters/foreign"
if make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" PREFIX="$TMP/legacy-override" \
    ADAPTERDIR="$TMP/legacy-override/share/tokenless/adapters" >/dev/null 2>&1; then
    printf 'ERROR: unmarked role override accepted\n' >&2; exit 1
fi
test ! -e "$TMP/legacy-override/bin/tokenless"
# Foreign markers also override the legacy exception.
printf 'npm:foreign\n' > "$TMP/legacy-override/share/tokenless/adapters/.tokenless-owner"
if make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" PREFIX="$TMP/legacy-override" >/dev/null 2>&1; then
    printf 'ERROR: foreign legacy resources overwritten\n' >&2; exit 1
fi
make -s -C "$SOURCE" uninstall PREFIX="$TMP/legacy-override" >/dev/null 2>&1
test "$(cat "$TMP/legacy-override/share/tokenless/adapters/foreign")" = keep
env -u AWPRJ make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" PREFIX="$TMP/namespaced"
test ! -e "$TMP/namespaced/libexec"
test -f "$TMP/namespaced/share/anolisa/adapters/tokenless/manifest.json"
grep -Fxq source-install:tokenless "$TMP/namespaced/share/anolisa/adapters/tokenless/.tokenless-owner"
grep -Fxq source-install:tokenless "$TMP/namespaced/share/anolisa/extensions/tokenless/.tokenless-owner"
# A later managed installation takes precedence over any retained source marker.
mkdir -p "$TMP/namespaced/share/anolisa/components/tokenless"
printf 'managed\n' > "$TMP/namespaced/share/anolisa/components/tokenless/component.toml"
if env -u AWPRJ make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" PREFIX="$TMP/namespaced" >/dev/null 2>&1; then
    printf 'ERROR: managed resources overwritten despite component contract\n' >&2; exit 1
fi
env -u AWPRJ make -s -C "$SOURCE" uninstall PREFIX="$TMP/namespaced" >/dev/null 2>&1
test -f "$TMP/namespaced/share/anolisa/adapters/tokenless/manifest.json"
test -f "$TMP/namespaced/share/anolisa/extensions/tokenless/cosh-extension.json"
env -u AWPRJ make -s -C "$SOURCE" uninstall PREFIX="$TMP/namespaced" \
    ADAPTERDIR="$TMP/namespaced/share/anolisa/adapters/tokenless///" \
    EXTENSIONDIR="$TMP/namespaced/share/anolisa/extensions/tokenless/" >/dev/null 2>&1
test -f "$TMP/namespaced/share/anolisa/adapters/tokenless/manifest.json"
test -f "$TMP/namespaced/share/anolisa/extensions/tokenless/cosh-extension.json"
rm "$TMP/namespaced/share/anolisa/components/tokenless/component.toml"
env -u AWPRJ make -s -C "$SOURCE" uninstall PREFIX="$TMP/namespaced"
test ! -e "$TMP/namespaced/share/anolisa/adapters/tokenless"
test ! -e "$TMP/namespaced/share/anolisa/extensions/tokenless"

# Older managed releases own both the standalone helper and its public link.
for target in install-core uninstall; do
    for layout_kind in default independent; do
        managed="$TMP/managed-helpers-$target-$layout_kind"
        managed_rtk=/usr/local/libexec/anolisa/tokenless/rtk
        managed_record="$managed/usr/local/share/anolisa/components/tokenless"
        mkdir -p "$managed/usr/local/bin" "$managed_record" "$(dirname "$managed$managed_rtk")"
        printf 'managed\n' > "$managed_record/component.toml"
        printf 'managed rtk\n' > "$managed$managed_rtk"
        managed_link="$managed_rtk"
        args=(BIN_DIR="$TMP/bin" DESTDIR="$managed" INSTALL_PROFILE=system PREFIX=/usr/local)
        if [ "$layout_kind" = independent ]; then
            args+=(AWPRJ=)
            managed_link=../libexec/anolisa/tokenless/rtk
            mkdir -p "$managed/usr/local/libexec/tokenless"
            printf 'stale rtk\n' > "$managed/usr/local/libexec/tokenless/rtk"
        fi
        ln -s "$managed_link" "$managed/usr/local/bin/rtk"
        env -u AWPRJ make -s -C "$SOURCE" "$target" "${args[@]}"
        test "$(cat "$managed$managed_rtk")" = 'managed rtk'
        test "$(readlink "$managed/usr/local/bin/rtk")" = "$managed_link"
        test ! -e "$managed/usr/local/libexec/tokenless"
    done
done

# Managed user helpers use the lib tree and a separately resolved data root.
user_prefix="$TMP/user-home/.local"
for target in install-core uninstall; do
    for xdg_data_home in '' "$TMP/xdg-data"; do
        managed="$TMP/managed-user-helpers-$target${xdg_data_home:+-xdg}"
        managed_bin="$managed$user_prefix/bin"
        managed_helpers="$managed$user_prefix/lib/anolisa/libexec/tokenless"
        stale_helpers="$managed$user_prefix/libexec/anolisa/tokenless"
        managed_record="$managed${xdg_data_home:-$user_prefix/share}/anolisa/components/tokenless"
        mkdir -p "$managed_bin" "$managed_helpers" "$stale_helpers" "$managed_record"
        printf 'managed\n' > "$managed_record/component.toml"
        for helper in rtk toon; do
            printf 'managed %s\n' "$helper" > "$managed_helpers/$helper"
            printf 'stale %s\n' "$helper" > "$stale_helpers/$helper"
            ln -s "../lib/anolisa/libexec/tokenless/$helper" "$managed_bin/$helper"
        done
        env -u AWPRJ -u PREFIX make -s -C "$SOURCE" "$target" \
            BIN_DIR="$TMP/bin" DESTDIR="$managed" INSTALL_PROFILE=user \
            HOME="$TMP/user-home" XDG_DATA_HOME="$xdg_data_home"
        test ! -e "$stale_helpers"
        for helper in rtk toon; do
            test "$(cat "$managed_helpers/$helper")" = "managed $helper"
            test "$(readlink "$managed_bin/$helper")" = "../lib/anolisa/libexec/tokenless/$helper"
        done
    done
done

# Unmanaged stale symlinks for both rtk and toon must be retired symmetrically
# across non-namespaced (AWPRJ=""), custom LIBEXECDIR, and orphaned user-lib layouts.
for target in install-core uninstall; do
    plain="$TMP/stale-plain-toon-$target"
    mkdir -p "$plain/usr/local/bin" "$plain/usr/local/libexec/tokenless"
    printf 'stale toon\n' > "$plain/usr/local/libexec/tokenless/toon"
    ln -s /usr/local/libexec/tokenless/toon "$plain/usr/local/bin/toon"
    env -u PREFIX make -s -C "$SOURCE" "$target" \
        BIN_DIR="$TMP/bin" DESTDIR="$plain" INSTALL_PROFILE=system PREFIX=/usr/local AWPRJ=
    test ! -L "$plain/usr/local/bin/toon"
    test ! -e "$plain/usr/local/libexec/tokenless"

    custom="$TMP/stale-custom-toon-$target"
    mkdir -p "$custom/opt/bin" "$custom/opt/custom-helpers"
    printf 'stale toon\n' > "$custom/opt/custom-helpers/toon"
    ln -s /opt/custom-helpers/toon "$custom/opt/bin/toon"
    ln -s /opt/foreign/rtk "$custom/opt/bin/rtk"
    env -u AWPRJ -u PREFIX make -s -C "$SOURCE" "$target" \
        BIN_DIR="$TMP/bin" DESTDIR="$custom" INSTALL_PROFILE=system PREFIX=/opt \
        BINDIR=/opt/bin LIBEXECDIR=/opt/custom-helpers
    test ! -L "$custom/opt/bin/toon"
    test ! -e "$custom/opt/custom-helpers/toon"
    test "$(readlink "$custom/opt/bin/rtk")" = "/opt/foreign/rtk"

    foreign_toon="$TMP/foreign-toon-$target"
    mkdir -p "$foreign_toon/opt/bin"
    ln -s /opt/foreign/toon "$foreign_toon/opt/bin/toon"
    env -u AWPRJ -u PREFIX make -s -C "$SOURCE" "$target" \
        BIN_DIR="$TMP/bin" DESTDIR="$foreign_toon" INSTALL_PROFILE=system PREFIX=/opt \
        BINDIR=/opt/bin LIBEXECDIR=/opt/custom-helpers
    test "$(readlink "$foreign_toon/opt/bin/toon")" = "/opt/foreign/toon"

    orphan="$TMP/orphan-user-rtk-$target"
    orphan_bin="$orphan$user_prefix/bin"
    orphan_helpers="$orphan$user_prefix/lib/anolisa/libexec/tokenless"
    mkdir -p "$orphan_bin" "$orphan_helpers"
    ln -s "../lib/anolisa/libexec/tokenless/rtk" "$orphan_bin/rtk"
    ln -s "../lib/anolisa/libexec/tokenless/toon" "$orphan_bin/toon"
    env -u AWPRJ -u PREFIX make -s -C "$SOURCE" "$target" \
        BIN_DIR="$TMP/bin" DESTDIR="$orphan" INSTALL_PROFILE=user HOME="$TMP/user-home"
    test ! -L "$orphan_bin/rtk"
    test ! -L "$orphan_bin/toon"
done

# A link that escapes DESTDIR must not use a component record outside the stage.
outside="$TMP/outside-stage"
mkdir -p "$outside/libexec/anolisa/tokenless" "$outside/share/anolisa/components/tokenless"
printf 'outside\n' > "$outside/libexec/anolisa/tokenless/rtk"
printf 'managed\n' > "$outside/share/anolisa/components/tokenless/component.toml"
for target in install-core uninstall; do
    stage="$TMP/escaping-helper-$target"
    mkdir -p "$stage/usr/local/bin"
    ln -s ../../../../outside-stage/libexec/anolisa/tokenless/rtk "$stage/usr/local/bin/rtk"
    env -u AWPRJ make -s -C "$SOURCE" "$target" \
        BIN_DIR="$TMP/bin" DESTDIR="$stage" INSTALL_PROFILE=system PREFIX=/usr/local
    test ! -L "$stage/usr/local/bin/rtk"
    test "$(cat "$outside/libexec/anolisa/tokenless/rtk")" = outside
done

# Foreign and unmarked shared trees must survive both install and uninstall.
for owner in unmarked npm:anolisa-tokenless@test curl-installer:test; do
    foreign="$TMP/foreign-${owner%%:*}"
    for directory in adapters extensions; do
        mkdir -p "$foreign/share/anolisa/$directory/tokenless"
        printf 'keep\n' > "$foreign/share/anolisa/$directory/tokenless/foreign"
        if [ "$owner" != unmarked ]; then
            printf '%s\n' "$owner" > "$foreign/share/anolisa/$directory/tokenless/.tokenless-owner"
        fi
    done
    if env -u AWPRJ make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" PREFIX="$foreign" >"$TMP/foreign-error" 2>&1; then
        printf 'ERROR: foreign resources overwritten\n' >&2; exit 1
    fi
    grep -Fq 'without source-install ownership' "$TMP/foreign-error"
    test ! -e "$foreign/bin/tokenless"
    env -u AWPRJ make -s -C "$SOURCE" uninstall PREFIX="$foreign" >"$TMP/foreign-warning" 2>&1
    grep -Fq 'preserving resources' "$TMP/foreign-warning"
    for directory in adapters extensions; do
        test "$(cat "$foreign/share/anolisa/$directory/tokenless/foreign")" = keep
    done
done
# An extension conflict must also fail before creating any adapter or core file.
mkdir -p "$TMP/foreign-extension/share/anolisa/extensions/tokenless"
printf 'keep\n' > "$TMP/foreign-extension/share/anolisa/extensions/tokenless/foreign"
if env -u AWPRJ make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" PREFIX="$TMP/foreign-extension" >/dev/null 2>&1; then
    printf 'ERROR: foreign extension overwritten\n' >&2; exit 1
fi
test ! -e "$TMP/foreign-extension/share/anolisa/adapters/tokenless"
test ! -e "$TMP/foreign-extension/bin/tokenless"

# Registration and uninstall follow the same resolved paths as file installation.
make -s -C "$SOURCE" adapter-scan PREFIX="$TMP/direct" | grep -Fq 'component: tokenless vtest'
make -s -C "$SOURCE" cosh-extension-install PREFIX="$TMP/direct" \
    COSH_EXTENSION_DIR="$TMP/cosh host/tokenless"
test -f "$TMP/cosh host/tokenless/cosh-extension.json"
make -s -C "$SOURCE" cosh-extension-uninstall PREFIX="$TMP/direct" \
    COSH_EXTENSION_DIR="$TMP/cosh host/tokenless"
test ! -e "$TMP/cosh host/tokenless"
# Legacy unmarked trees can still be removed using explicit AWPRJ=.
rm "$TMP/direct/share/tokenless/adapters/.tokenless-owner" "$TMP/direct/share/tokenless/cosh-extension/.tokenless-owner"
make -s -C "$SOURCE" uninstall PREFIX="$TMP/direct"
test ! -e "$TMP/direct/bin/tokenless"
test ! -e "$TMP/direct/bin/rtk"
test ! -e "$TMP/direct/libexec/tokenless/rtk"
test ! -e "$TMP/direct/share/tokenless/adapters"
test ! -e "$TMP/direct/share/tokenless/cosh-extension"

# An absent source must not destroy an existing host registration.
mkdir -p "$TMP/cosh-preserve"
printf 'keep\n' > "$TMP/cosh-preserve/existing"
if make -s -C "$SOURCE" cosh-extension-install PREFIX="$TMP/missing" \
    COSH_EXTENSION_DIR="$TMP/cosh-preserve" >/dev/null 2>&1; then
    printf 'ERROR: missing adapter resources accepted\n' >&2; exit 1
fi
test -f "$TMP/cosh-preserve/existing"

# setup dispatches build, prebuilt install, then framework registration.
cat > "$TMP/setup-make" <<'SETUPMAKE'
#!/usr/bin/env bash
set -e
printf '%s\n' "$1" >> "$SETUP_LOG"
case "$1" in
    build|adapter-install) ;;
    install) exec make -s -C "$SETUP_SOURCE" install \
        BIN_DIR="$SETUP_BIN" ;;
    *) exit 1 ;;
esac
SETUPMAKE
chmod 0755 "$TMP/setup-make"
export SETUP_LOG="$TMP/setup.log" SETUP_SOURCE="$SOURCE" SETUP_BIN="$TMP/bin"
make -s -C "$SOURCE" setup MAKE="$TMP/setup-make" PREFIX="$TMP/setup-prefix"
test "$(cat "$SETUP_LOG")" = "$(printf 'build\ninstall\nadapter-install')"
test -f "$TMP/setup-prefix/share/tokenless/adapters/manifest.json"

for target in stage-package stage-package-core stage-package-plugin stage-package-skills install-skills; do
    if make -s -n -C "$SOURCE" "$target" >/dev/null 2>&1; then
        printf 'ERROR: unsupported install/staging target exists: %s\n' "$target" >&2; exit 1
    fi
done
# Core installation must work without any built framework bundles.
# User installation separates executable and XDG resource roots.
make -s -C "$SOURCE" install INSTALL_PROFILE=user PREFIX="$TMP/user-prefix" \
    BIN_DIR="$TMP/bin" HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/user-data"
test -x "$TMP/user-prefix/bin/tokenless"
for uid in 0 1001; do
    stage="$TMP/uid-install-$uid"
    env -u INSTALL_PROFILE -u PREFIX PATH="$UID_TOOLS:$PATH" DELIVERY_TEST_UID="$uid" \
        HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/xdg-data" \
        make -s -C "$SOURCE" install-core BIN_DIR="$TMP/bin" DESTDIR="$stage"
    if [ "$uid" = 0 ]; then
        test -x "$stage/usr/local/bin/tokenless"
    else
        test -x "$stage$TMP/user-home/.local/bin/tokenless"
    fi
done
test ! -e "$TMP/user-prefix/bin/rtk"
test -f "$TMP/user-data/tokenless/adapters/common/tool-ready-spec.json"
test -f "$TMP/user-data/tokenless/cosh-extension/cosh-extension.json"
HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/user-data" make -s -C "$SOURCE" adapter-scan \
    INSTALL_PROFILE=user PREFIX="$TMP/user-prefix" | grep -Fq 'component: tokenless vtest'
HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/user-data" make -s -C "$SOURCE" uninstall \
    INSTALL_PROFILE=user PREFIX="$TMP/user-prefix"
test ! -e "$TMP/user-prefix/bin/tokenless"
test ! -e "$TMP/user-data/tokenless/adapters"
test ! -e "$TMP/user-data/tokenless/cosh-extension"
env -u AWPRJ make -s -C "$SOURCE" install INSTALL_PROFILE=user PREFIX="$TMP/user-prefix" \
    BIN_DIR="$TMP/bin" HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/user-data"
test -f "$TMP/user-data/anolisa/adapters/tokenless/manifest.json"
test -f "$TMP/user-data/anolisa/extensions/tokenless/cosh-extension.json"
env -u AWPRJ make -s -C "$SOURCE" uninstall INSTALL_PROFILE=user PREFIX="$TMP/user-prefix" \
    HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/user-data"
test ! -e "$TMP/user-prefix/bin/tokenless"
test ! -e "$TMP/user-data/anolisa/adapters/tokenless"
test ! -e "$TMP/user-data/anolisa/extensions/tokenless"
mv "$ADAPTERS/openclaw/dist/index.js" "$TMP/group-plugin.saved"
make -s -C "$SOURCE" install-core BIN_DIR="$TMP/bin" DESTDIR="$TMP/core-only"
test -x "$TMP/core-only/usr/bin/tokenless"
test ! -e "$TMP/core-only/usr/libexec"
test ! -e "$TMP/core-only/usr/share/tokenless/adapters"
test ! -e "$TMP/core-only/usr/share/tokenless/cosh-extension"
env -u AWPRJ make -s -C "$SOURCE" install-core BIN_DIR="$TMP/bin" DESTDIR="$TMP/core-default"
test -x "$TMP/core-default/usr/bin/tokenless"
test ! -e "$TMP/core-default/usr/share/anolisa/adapters/tokenless"
test ! -e "$TMP/core-default/usr/share/anolisa/extensions/tokenless"
mv "$ADAPTERS/dsh/dist/index.js" "$TMP/group-dsh.saved"
mv "$ADAPTERS/manifest.json" "$TMP/group-manifest.saved"
env -u AWPRJ make -s -C "$SOURCE" install-core-with-cosh BIN_DIR="$TMP/bin" DESTDIR="$TMP/core-with-cosh"
test -x "$TMP/core-with-cosh/usr/bin/tokenless"
test ! -e "$TMP/core-with-cosh/usr/share/anolisa/adapters/tokenless"
cosh_extension="$TMP/core-with-cosh/usr/share/anolisa/extensions/tokenless"
cmp "$ADAPTERS/common/cosh-extension.json" "$cosh_extension/cosh-extension.json"
test -x "$cosh_extension/hooks/rewrite_hook.py"
test "$(cat "$cosh_extension/.tokenless-owner")" = source-install:tokenless
env -u AWPRJ make -s -C "$SOURCE" uninstall DESTDIR="$TMP/core-with-cosh"
test ! -e "$cosh_extension"

env -u AWPRJ make -s -C "$SOURCE" install-core-with-cosh INSTALL_PROFILE=user PREFIX="$TMP/user-prefix" \
    BIN_DIR="$TMP/bin" HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/user-data"
test -x "$TMP/user-prefix/bin/tokenless"
test -f "$TMP/user-data/anolisa/extensions/tokenless/cosh-extension.json"
test ! -e "$TMP/user-data/anolisa/adapters/tokenless"
env -u AWPRJ make -s -C "$SOURCE" uninstall INSTALL_PROFILE=user PREFIX="$TMP/user-prefix" \
    HOME="$TMP/user-home" XDG_DATA_HOME="$TMP/user-data"

mv "$TMP/group-manifest.saved" "$ADAPTERS/manifest.json"
mv "$TMP/group-dsh.saved" "$ADAPTERS/dsh/dist/index.js"
mv "$TMP/group-plugin.saved" "$ADAPTERS/openclaw/dist/index.js"

check_missing_input() {
    local target="$1" relative="$2" diagnostic="$3"
    local stage="$TMP/missing-input" input="$ADAPTERS/$relative"
    mv "$input" "$TMP/missing-input.saved"
    if env -u AWPRJ make -s -C "$SOURCE" "$target" BIN_DIR="$TMP/bin" \
        DESTDIR="$stage" >"$TMP/missing-input.log" 2>&1; then
        printf 'ERROR: %s accepted missing input: %s\n' "$target" "$relative" >&2
        exit 1
    fi
    grep -Fq "$diagnostic: $input" "$TMP/missing-input.log"
    test ! -e "$stage"
    mv "$TMP/missing-input.saved" "$input"
}

for relative in common/cosh-extension.json cosh-ng/hook_adapter.py; do
    check_missing_input install-core-with-cosh "$relative" 'missing prebuilt plugin input'
done
for relative in common/hooks common/commands; do
    check_missing_input install-core-with-cosh "$relative" 'missing plugin resource directory'
done
for relative in manifest.json dsh/dist/index.js; do
    check_missing_input install-plugins "$relative" 'missing prebuilt plugin input'
done

mv "$TMP/bin" "$TMP/group-binaries.saved"
make -s -C "$SOURCE" install-plugins BIN_DIR="$TMP/bin" DESTDIR="$TMP/plugins-only"
test -f "$TMP/plugins-only/usr/share/tokenless/adapters/openclaw/dist/index.js"
test -f "$TMP/plugins-only/usr/share/tokenless/cosh-extension/cosh-extension.json"
test ! -e "$TMP/plugins-only/usr/bin"
test ! -e "$TMP/plugins-only/usr/libexec"
mv "$TMP/group-binaries.saved" "$TMP/bin"
make -s -j4 -C "$SOURCE" install-core install-plugins BIN_DIR="$TMP/bin" DESTDIR="$TMP/group-union" AWPRJ=example
make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" DESTDIR="$TMP/group-all" AWPRJ=example
# Upgrading the core and Cosh extension must preserve the existing adapter inventory.
make -s -C "$SOURCE" install-core-with-cosh BIN_DIR="$TMP/bin" DESTDIR="$TMP/group-union" AWPRJ=example
python3 - "$TMP/group-union" "$TMP/group-all" <<'PYGROUP'
from pathlib import Path
import sys

def inventory(root):
    return {str(p.relative_to(root)): (p.readlink().as_posix() if p.is_symlink() else p.read_bytes(), p.lstat().st_mode & 0o777)
            for p in root.rglob('*') if p.is_file() or p.is_symlink()}
assert inventory(Path(sys.argv[1])) == inventory(Path(sys.argv[2]))
PYGROUP
mv "$TMP/bin/tokenless" "$TMP/bin/tokenless.saved"
if make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" DESTDIR="$TMP/missing-binary" >/dev/null 2>&1; then
    printf 'ERROR: install accepted a missing binary\n' >&2; exit 1
fi
test ! -e "$TMP/missing-binary"
mv "$TMP/bin/tokenless.saved" "$TMP/bin/tokenless"
mv "$ADAPTERS/openclaw/dist/index.js" "$TMP/plugin.saved"
if make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" DESTDIR="$TMP/missing-plugin" >/dev/null 2>&1; then
    printf 'ERROR: install accepted a missing plugin input\n' >&2; exit 1
fi
test ! -e "$TMP/missing-plugin"
mv "$TMP/plugin.saved" "$ADAPTERS/openclaw/dist/index.js"
mkdir -p "$TMP/outside"
ln -s "$TMP/outside" "$TMP/link"
for destination in "$TMP/link" "$TMP/link/child" "$TMP/../escape" relative / //; do
    if make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" DESTDIR="$destination" >/dev/null 2>&1; then
        printf 'ERROR: unsafe staging root accepted: %s\n' "$destination" >&2; exit 1
    fi
done
for namespace in '' anolisa; do
    unsafe_adapterdir="$(layout INSTALL_PROFILE=system PREFIX=/usr AWPRJ="$namespace" | sed -n 's/^ADAPTERDIR=//p')"
    unsafe="$TMP/unsafe-${namespace:-independent}"
    mkdir -p "$unsafe$unsafe_adapterdir"
    ln -s "$TMP/outside" "$unsafe$unsafe_adapterdir/common"
    if make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" DESTDIR="$unsafe" AWPRJ="$namespace" >/dev/null 2>&1; then
        printf 'ERROR: symbolic link in target tree accepted\n' >&2; exit 1
    fi
done
# Ownership checks must not follow a marker supplied as a symbolic link.
marker_dir="$TMP/unsafe-marker/usr/share/anolisa/adapters/tokenless"
mkdir -p "$marker_dir"
printf 'keep\n' > "$TMP/marker-outside"
ln -s "$TMP/marker-outside" "$marker_dir/.tokenless-owner"
for target in install uninstall; do
    if env -u AWPRJ make -s -C "$SOURCE" "$target" BIN_DIR="$TMP/bin" DESTDIR="$TMP/unsafe-marker" >/dev/null 2>&1; then
        printf 'ERROR: symbolic ownership marker accepted\n' >&2; exit 1
    fi
done
test "$(cat "$TMP/marker-outside")" = keep
test -z "$(find "$TMP/outside" -mindepth 1 -print -quit)"
mkdir -p "$TMP/shared/usr/bin" "$TMP/shared/other-component"
ln -s "$TMP/outside" "$TMP/shared/other-component/runtime"
ln -s /unrelated/target "$TMP/shared/usr/bin/other-command"
# An rtk that Tokenless did not install is neither replaced nor rejected.
ln -s /opt/rtk/bin/rtk "$TMP/shared/usr/bin/rtk"
make -s -C "$SOURCE" install BIN_DIR="$TMP/bin" DESTDIR="$TMP/shared"
test -x "$TMP/shared/usr/bin/tokenless"
test -L "$TMP/shared/usr/bin/other-command"
test "$(readlink "$TMP/shared/usr/bin/rtk")" = /opt/rtk/bin/rtk
if AWPRJ= bash "$ROOT/packaging/raw/package.sh" stage >"$TMP/raw-error" 2>&1; then
    printf 'ERROR: incompatible raw namespace accepted\n' >&2; exit 1
fi
grep -Fq 'raw packages require AWPRJ=anolisa' "$TMP/raw-error"

# The old auto-building user installation is explicit; unified install never
# reaches these recipes, and setup keeps its historical host-registration flow.
legacy_plan="$(make -s -n -C "$ROOT" install-legacy INSTALL_PROFILE=user PREFIX="$TMP/legacy")"
grep -Fq 'cargo build --release' <<< "$legacy_plan"
grep -Fq "install -p -m 0755 target/release/tokenless $TMP/legacy/bin/" <<< "$legacy_plan"
grep -Fxq 'setup:' "$ROOT/Makefile"

# Model the two guarded RPM ownership entries without requiring rpmbuild.
python3 - "$ROOT/packaging/rpm/tokenless.spec.in" <<'PY'
import re
import sys
from pathlib import Path

section = Path(sys.argv[1]).read_text().split("%files\n", 1)[1].split("\n%post", 1)[0]

def directory_entries(adapter: str, extension: str) -> set[str]:
    macros = {
        "_datadir": "/usr/share",
        "_adapterdir_tokenless": adapter,
        "_extensiondir_tokenless": extension,
    }
    entries = set()
    active = True
    for line in section.splitlines():
        expanded = re.sub(r"%\{([^}]+)\}", lambda match: macros.get(match[1], match[0]), line)
        if expanded.startswith("%if "):
            comparison = re.fullmatch(r'%if "([^"]*)" == "([^"]*)"', expanded)
            assert comparison, expanded
            active = comparison[1] == comparison[2]
        elif expanded == "%endif":
            active = True
        elif active and expanded.startswith("%dir "):
            entries.add(expanded.split()[-1])
    return entries

legacy = directory_entries("/usr/share/anolisa/adapters/tokenless", "/usr/share/anolisa/extensions/tokenless")
assert "/usr/share/anolisa/adapters" in legacy
assert "/usr/share/anolisa/extensions" in legacy
custom = directory_entries("/opt/tokenless/adapters", "/opt/tokenless/cosh-extension")
assert "/usr/share/anolisa/adapters" not in custom
assert "/usr/share/anolisa/extensions" not in custom
assert "/opt/tokenless/adapters" in custom
assert "/opt/tokenless/cosh-extension" in custom
PY

# Root parsing must not invoke toolchains; explicit environment and CLI values
# remain distinct from legacy file-origin install defaults in mixed goals.
python3 - "$ROOT" "$TMP" <<'PYROOT'
import os
import subprocess
import sys
from pathlib import Path

root, work = map(Path, sys.argv[1:])
if root.name == "tokenless":
    import json
    assert json.loads((root / "packaging/npm/package.json").read_text())["type"] == "module"
traps = work / "parse-traps"
traps.mkdir()
log = work / "unexpected-tools"
for tool in ("node", "npm", "cargo", "rustup"):
    script = traps / tool
    script.write_text('#!/bin/sh\nprintf "%s\\n" "$0" >> "$DELIVERY_TEST_LOG"\nexit 97\n')
    script.chmod(0o755)
env = {key: value for key, value in os.environ.items()
       if key not in {"AWPRJ", "PREFIX", "INSTALL_PROFILE", "BINDIR", "DATADIR"}}
env.update(PATH=f"{traps}:{os.environ['PATH']}", DELIVERY_TEST_LOG=str(log), INSTALL_PROFILE="system")
result = subprocess.run(["make", "-s", "-C", str(root), "layout"], env=env, text=True, capture_output=True)
assert result.returncode == 0, result.stderr
assert "PREFIX=/usr/local\n" in result.stdout, result.stdout
assert not log.exists(), log.read_text() if log.exists() else ""
env.update(AWPRJ="anolisa", PREFIX="/opt/environment", BINDIR="/opt/commands")
result = subprocess.run(["make", "-s", "-C", str(root), "layout", "AWPRJ="], env=env, text=True, capture_output=True)
assert result.returncode == 0, result.stderr
assert "AWPRJ=\n" in result.stdout and "PREFIX=/opt/environment" in result.stdout
assert "BINDIR=/opt/commands" in result.stdout
assert f"DATADIR=/opt/environment/share/{root.name}" in result.stdout
assert not log.exists()
if root.name == "tokenless":
    env.pop("INSTALL_PROFILE", None)
    for key in ("AWPRJ", "PREFIX", "BINDIR"):
        env.pop(key)
    target = "delivery-test-legacy:;@printf '%s\\n' 'LEGACY=$(INSTALL_PROFILE)|$(PREFIX)|$(AWPRJ)' 'DEFAULT=$(.DEFAULT_GOAL)'"
    probe = work / "legacy-probe.mk"
    probe.write_text(target + "\n")
    for goals in (("layout", "delivery-test-legacy"), ("delivery-test-legacy", "layout")):
        result = subprocess.run(["make", "-s", "-C", str(root), "-f", "Makefile", "-f", str(probe), *goals],
                                env=env, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        assert f"LEGACY=user|{Path.home()}/.local|anolisa" in result.stdout, result.stdout
        data = "/usr/local/share" if os.geteuid() == 0 else (env.get("XDG_DATA_HOME") or str(Path.home() / ".local/share"))
        assert f"DATADIR={data}/anolisa/tokenless" in result.stdout, result.stdout
        assert "DEFAULT=all" in result.stdout
    assert not log.exists()
PYROOT

test ! -e "$DELIVERY_TEST_LOG"

printf 'tokenless prebuilt install tests passed\n'
