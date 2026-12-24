#!/usr/bin/env bash
# Exercise build-cli-v2 with fixture toolchains, including linkers that ignore -z.
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# The fixture builder below checks profile selection but does not run Cargo.
python3 - <<'PY'
import tomllib

with open("v2/Cargo.toml", "rb") as manifest:
    daemon = tomllib.load(manifest)["profile"]["daemon-release"]
for key, expected in {"inherits": "release", "opt-level": "z", "lto": "fat", "codegen-units": 1}.items():
    if daemon.get(key) != expected:
        raise SystemExit(f"daemon-release requires {key} = {expected!r}")
PY

cat > "$tmp/builder" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
dir=$CARGO_TARGET_DIR/${RAW_RUST_TARGET:-}
[[ "$*" == *"--locked --offline"* ]]
[[ $CARGO_HOME == */cargo-home && -n $ASC_GATEWAY_DATADIR ]]
case "$1" in
    build)
        [[ "$*" == *"--release"*"--workspace --exclude asc-daemon" ]]
        mkdir -p "$dir/release"
        for name in agent-sec-cli agent-sec-daemon-health asc-sandbox-docker-guard; do
            echo cli > "$dir/release/$name"
        done
        ;;
    rustc)
        [[ "$*" == *"--profile daemon-release"*"-p asc-daemon --bin agent-sec-daemon"* ]]
        mkdir -p "$dir/daemon-release"
        echo "$*" > "$dir/daemon-release/agent-sec-daemon"
        ;;
    *) exit 1 ;;
esac
EOF
cat > "$tmp/rustc" <<'EOF'
#!/bin/sh
cat >/dev/null
while [ "$1" != -o ]; do shift; done
printf '#!/bin/sh\nexit 0\n' > "$2"
chmod +x "$2"
EOF
cat > "$tmp/readelf" <<'EOF'
#!/bin/sh
case "$2" in
    */probe) [ "$PROBE" = supported ] || exit 0 ;;
    *) grep -q 'pack-relative-relocs' "$2" || exit 0 ;;
esac
echo '0x00000024 (RELR) 0x3520'
if [ "$2" != "${BROKEN_ELF:-}" ]; then
    echo '0x01c0: Name: GLIBC_ABI_DT_RELR Flags: none Version: 27'
fi
EOF
chmod +x "$tmp"/{builder,rustc,readelf}
export PATH="$tmp:$PATH" PROBE=supported

build() {
    make -s build-cli-v2 OFFLINE_BUILD=1 BUILD_DIR="$tmp/stage" \
        RAW_RUST_BUILDER="$tmp/builder" V2_CARGO_TARGET_DIR="$tmp/target" "$@"
}

bin="$tmp/stage/v2/bin"
for target in x86_64.alnx4 x86_64.alinux4; do
    build V2_RPM_TARGET="$target"
    grep -q -- '-- -C link-arg=-Wl,-z,pack-relative-relocs' "$bin/agent-sec-daemon"
done
for name in agent-sec-cli agent-sec-daemon-health asc-sandbox-docker-guard; do
    grep -qx cli "$bin/$name"
done
# ALinux 3 also uses the .al8 dist tag. Even a capable builder must not
# raise the minimum loader requirement for these targets.
for target in "" x86_64.al8 x86_64.alnx3 x86_64.alinux3 aarch64.alnx4; do
    build V2_RPM_TARGET="$target"
    if grep -q 'pack-relative-relocs' "$bin/agent-sec-daemon"; then exit 1; fi
done
build V2_RPM_TARGET=x86_64.alnx4 RAW_RUST_TARGET=x86_64-unknown-linux-gnu
if grep -q 'pack-relative-relocs' "$bin/agent-sec-daemon"; then exit 1; fi
PROBE=ignored build V2_RPM_TARGET=x86_64.alnx4
if grep -q 'pack-relative-relocs' "$bin/agent-sec-daemon"; then exit 1; fi
export BROKEN_ELF="$tmp/target/daemon-release/agent-sec-daemon"
if build V2_RPM_TARGET=x86_64.alnx4 2>"$tmp/errors"; then exit 1; fi
grep -q 'refusing to package' "$tmp/errors"

# Only the explicit sidecar target should stage the probe. Reuse the fixture
# compiler so host packaging tests do not require Clang or libbpf.
[[ ! -e "$tmp/stage/v2/cgroup-probe" ]]
printf '#!/bin/sh\nexit 0\n' > "$tmp/pkg-config"
chmod +x "$tmp/pkg-config"
touch "$tmp/vmlinux_x86.h"
make -s stage-kubernetes-cgroup-probe BUILD_DIR="$tmp/stage" TARGET_ARCH=x86_64 \
    CC="$tmp/rustc" CLANG="$tmp/rustc" BPF_HEADERS="$tmp" \
    PREFIX=/opt/vendor DESTDIR="$tmp/host" </dev/null
probe="$tmp/stage/v2/cgroup-probe/rootfs/usr/libexec/agent-sec/kubernetes-memory-cgroup"
[[ -x "$probe" && -s "$probe.bpf.o" && ! -e "$tmp/host" ]]
