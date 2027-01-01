#!/usr/bin/env bash
# Build the daemon using the same Cargo or Cross invocation as the other V2 binaries.
set -euo pipefail
export LC_ALL=C

binary=$1
rpm_target=$2
shift 2

# Some linkers silently ignore an unsupported -z option. Require both the
# relocation table and the glibc version dependency, or neither for portable builds.
verify_relr() {
    readelf -WdV "$1" | awk -v expected="$2" '
        $2 == "(RELR)" { table = 1 }
        /Name: GLIBC_ABI_DT_RELR[[:space:]]/ { abi = 1 }
        END { exit (table + 0 != expected || abi + 0 != expected) }
    '
}

relr=0
# Only a native ALinux 4 RPM guarantees a compatible minimum loader. The
# builder's own glibc version says nothing about a raw archive's destinations.
if [[ $rpm_target == x86_64.alnx4 || $rpm_target == x86_64.alinux4 ]]; then
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    flag=link-arg=-Wl,-z,pack-relative-relocs
    if printf 'fn main() {}\n' | rustc --target x86_64-unknown-linux-gnu -C relocation-model=pic \
        -C "$flag" -o "$tmp/probe" - && verify_relr "$tmp/probe" 1 && "$tmp/probe"; then
        relr=1
        set -- "$@" -- -C "$flag"
    else
        echo "warning: RELR probe failed, building the daemon without packed relocations" >&2
    fi
fi

echo "agent-sec-daemon: target=${rpm_target:-portable} RELR=$relr"
"$@"
verify_relr "$binary" "$relr" || {
    echo "ERROR: expected RELR=$relr in $binary, refusing to package it" >&2
    exit 1
}
