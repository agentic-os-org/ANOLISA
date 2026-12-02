#!/usr/bin/env bash
set -euo pipefail

arch=$(uname -m)
if [[ $(uname -s) != Linux || $(getconf GNU_LIBC_VERSION) != 'glibc 2.17' ||
    ( "$arch" != x86_64 && "$arch" != aarch64 ) ]]; then
    echo 'error: portable RPM requires x86_64 or aarch64 Linux with glibc 2.17.' >&2
    exit 1
fi
for tool in gcc rustc cargo rpm rpmbuild rpmspec; do
    if ! command -v "$tool" >/dev/null; then
        echo "error: portable RPM build requires $tool." >&2
        exit 1
    fi
done

component_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
output_dir=${1:?provide an output directory}
version=$(sed -n '/^\[workspace\.package\]/,/^\[/s/^version = "\([^"]*\)"/\1/p' "$component_root/Cargo.toml")
if [[ ! $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo 'error: portable RPM requires a numeric workspace release version.' >&2
    exit 1
fi
topdir=$(mktemp -d)
trap 'rm -rf -- "$topdir"' EXIT
mkdir -p "$topdir"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}
spec="$topdir/SPECS/cosh-ng-portable.spec"
sed "s/@VERSION@/$version/g" "$component_root/packaging/rpm/cosh-ng-portable.spec.in" >"$spec"
archive_name=$(rpmspec -q --rpms --target "$arch" --qf '%{NAME}-%{VERSION}\n' "$spec")
source_archive="$topdir/SOURCES/$archive_name.tar.gz"
archive_mtime=${SOURCE_DATE_EPOCH:+@$SOURCE_DATE_EPOCH}

(
    cd "$component_root"
    find .cargo/config.toml Cargo.toml Cargo.lock LICENSE Makefile rust-toolchain.toml crates packaging \
        \( -name target -o -name .git -o -name .DS_Store -o -name '.env*' \) -prune -o -print0 \
        | LC_ALL=C sort -z \
        | tar --format=gnu --no-recursion --null -T - --transform="s|^|$archive_name/|S" \
            --mtime="${archive_mtime:-2000-01-01 UTC}" \
            --numeric-owner --owner=0 --group=0 -cf - \
        | gzip -n >"$source_archive"
)

rustc --version
cargo --version
# Rust can be installed outside the builder's RPM database.
rpmbuild -bb --nodeps --target "$arch" --define "_topdir $topdir" "$spec"

rpms=()
while IFS= read -r -d '' rpm; do
    rpms+=("$rpm")
done < <(find "$topdir/RPMS" -type f -name '*.rpm' -print0)
if [[ ${#rpms[@]} -ne 1 ]]; then
    echo 'error: expected exactly one portable RPM.' >&2
    exit 1
fi
rpm=${rpms[0]}
rpm -qp --requires "$rpm" | awk '
    match($0, /\(GLIBC_[^)]+\)/) {
        seen = 1
        requirement = substr($0, RSTART + 1, RLENGTH - 2)
        split(substr(requirement, 7), version, ".")
        if (requirement !~ /^GLIBC_[0-9]+\.[0-9]+(\.[0-9]+)?$/ ||
            version[1] > 2 || (version[1] == 2 &&
            (version[2] > 17 || (version[2] == 17 && version[3] > 0)))) {
            print "error: portable RPM exceeds the glibc 2.17 baseline: " requirement > "/dev/stderr"
            incompatible = 1
        }
    }
    END {
        if (!seen) print "error: portable RPM has no glibc requirements to verify." > "/dev/stderr"
        exit (!seen || incompatible)
    }
'

mkdir -p -- "$output_dir"
cp -- "$rpm" "$source_archive" "$output_dir/"
printf '%s\n' "$output_dir/${rpm##*/}" "$output_dir/$archive_name.tar.gz"
