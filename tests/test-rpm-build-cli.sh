#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/scripts"
cp "$root/scripts/rpm-build.sh" "$tmp/scripts/rpm-build.sh"
chmod +x "$tmp/scripts/rpm-build.sh"

# --help and -h should succeed without rpmbuild and without creating scripts/rpmbuild/
for flag in --help -h; do
    out=$(RPMBUILD=/nonexistent/rpmbuild bash "$tmp/scripts/rpm-build.sh" "$flag" 2>&1)
    grep -Fq "Usage:" <<< "$out"
    if [ -e "$tmp/scripts/rpmbuild" ]; then
        echo "rpm-build.sh $flag unexpectedly created scripts/rpmbuild" >&2
        exit 1
    fi
done

# Unknown package should fail without creating scripts/rpmbuild/
set +e
out=$(RPMBUILD=/usr/bin/true bash "$tmp/scripts/rpm-build.sh" unknown-target 2>&1)
rc=$?
set -e
if [ "$rc" -eq 0 ]; then
    echo "rpm-build.sh unexpectedly accepted unknown-target" >&2
    exit 1
fi
grep -Fq "Unknown package: unknown-target" <<< "$out"
grep -Fq "Usage:" <<< "$out"
if [ -e "$tmp/scripts/rpmbuild" ]; then
    echo "rpm-build.sh unknown-target unexpectedly created scripts/rpmbuild" >&2
    exit 1
fi

# Missing argument should fail without creating scripts/rpmbuild/
set +e
out=$(RPMBUILD=/usr/bin/true bash "$tmp/scripts/rpm-build.sh" 2>&1)
rc=$?
set -e
if [ "$rc" -eq 0 ]; then
    echo "rpm-build.sh unexpectedly succeeded with no arguments" >&2
    exit 1
fi
grep -Fq "Usage:" <<< "$out"
if [ -e "$tmp/scripts/rpmbuild" ]; then
    echo "rpm-build.sh with no args unexpectedly created scripts/rpmbuild" >&2
    exit 1
fi
