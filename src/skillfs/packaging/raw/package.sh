#!/usr/bin/env bash
# Assemble skillfs runtime files without building or executing cross binaries.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ROOT="${SKILLFS_SOURCE_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
BIN_DIR="${BIN_DIR:-$SOURCE_ROOT/target/release}"
CONTRACT="${RAW_CONTRACT:-$SOURCE_ROOT/packaging/anolisa/raw/component.toml}"
TARGET_OS="${TARGET_OS:-linux}"
TARGET_ARCH="${TARGET_ARCH:-$(uname -m)}"
BUILD_METADATA="${SKILLFS_BUILD_METADATA:-$BIN_DIR/skillfs-build.toml}"
COMMAND="${1:-}"

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

case "$COMMAND" in stage | package) ;; *) die "usage: $0 {stage|package}" ;; esac
# Raw manifests describe the legacy archive tree, not arbitrary install layouts.
if [ "${AWPRJ+x}" = x ] && [ "$AWPRJ" != anolisa ]; then
    die "raw payload requires AWPRJ=anolisa; use make install DESTDIR=<temporary-root> for independent layouts"
fi
case "$TARGET_OS/$TARGET_ARCH" in
    linux/x86_64 | linux/aarch64) ;;
    *) die "unsupported skillfs target: $TARGET_OS/$TARGET_ARCH" ;;
esac

validate_stage_root() {
    local stage="$1"
    local normalized content current parent
    [ -n "$stage" ] || die "DESTDIR is required by stage"
    normalized="$stage"
    content="$(printf '%s' "$normalized" | tr -d '/')"
    [ -n "$content" ] || die "DESTDIR must not be the filesystem root"
    case "/$normalized/" in
        */../* | */./*) die "DESTDIR contains dot segments: $stage" ;;
    esac
    case "$normalized" in
        /*) ;;
        *) die "DESTDIR must be an absolute path: $stage" ;;
    esac
    while [ "${#normalized}" -gt 1 ]; do
        case "${normalized: -1}" in
            /) normalized="${normalized%?}" ;;
            *) break ;;
        esac
    done
    current="$normalized"
    while [ -n "$current" ]; do
        if [ -L "$current" ]; then
            if [ "$current" = "$normalized" ]; then
                die "DESTDIR must not be a symlink"
            fi
            die "DESTDIR ancestor must not be a symlink: $current"
        fi
        if [ "$current" != "$normalized" ] && [ -e "$current" ] && [ ! -d "$current" ]; then
            die "DESTDIR ancestor is not a directory: $current"
        fi
        [ "$current" = "/" ] && break
        case "$current" in
            */*)
                parent="${current%/*}"
                if [ -z "$parent" ]; then
                    parent="/"
                fi
                [ "$parent" = "$current" ] && break
                current="$parent"
                ;;
            *) break ;;
        esac
    done
    if [ -e "$normalized" ] && [ ! -d "$normalized" ]; then
        die "DESTDIR must be a directory"
    fi
}
if [ "$COMMAND" = stage ]; then
    validate_stage_root "${DESTDIR:-}"
fi
[ -x "$BIN_DIR/skillfs" ] || die "missing executable: $BIN_DIR/skillfs"
VERSION="$(python3 "$SCRIPT_DIR/verify-release.py" "$SOURCE_ROOT" "$CONTRACT" \
    --os "$TARGET_OS" --arch "$TARGET_ARCH")"

if [ -n "${SKILLFS_BUILD_METADATA:-}" ] || [ -f "$BUILD_METADATA" ]; then
    python3 "$SCRIPT_DIR/verify-binaries.py" "$BIN_DIR/skillfs" \
        --arch "$TARGET_ARCH" --metadata "$BUILD_METADATA" --component-version "$VERSION"
else
    [ "$(uname -s)/$(uname -m)" = "Linux/$TARGET_ARCH" ] \
        || die "cross-target packaging requires build metadata: $BUILD_METADATA"
    python3 "$SCRIPT_DIR/verify-binaries.py" "$BIN_DIR/skillfs" \
        --arch "$TARGET_ARCH" --component-version "$VERSION"
    REPORTED="$("$BIN_DIR/skillfs" --version)"
    [ "$REPORTED" = "skillfs $VERSION" ] || die "binary reports $REPORTED, expected $VERSION"
fi

stage_payload() {
    local stage="$1"
    if [ -d "$stage" ] && [ -n "$(find "$stage" -mindepth 1 -print -quit)" ]; then
        die "staging directory must be empty: $stage"
    fi
    install -d -m 0755 "$stage/.anolisa"
    install -m 0644 "$CONTRACT" "$stage/.anolisa/component.toml"
    make -s -C "$SOURCE_ROOT" install-core-files install-skills-files \
        SOURCE_DIR="$SOURCE_ROOT" BINARY="$BIN_DIR/skillfs" DESTDIR="$stage" \
        BINDIR=/bin DOCDIR=/share/doc/skillfs SKILLDIR=/share/anolisa/skills/skillfs-mount
    find "$stage" -type d -exec chmod 0755 {} +
    find "$stage" -type f -exec chmod 0644 {} +
    chmod 0755 "$stage/bin/skillfs"
    [ -z "$(find "$stage" -type l -print -quit)" ] || die "raw payload contains a symlink"
}

if [ "$COMMAND" = stage ]; then
    stage_payload "$DESTDIR"
    exit 0
fi
OUTPUT_DIR="${OUTPUT_DIR:-$SOURCE_ROOT/target/raw}"
EPOCH="${SOURCE_DATE_EPOCH:-$(git -C "$SOURCE_ROOT" log -1 --format=%ct -- .)}"
case "$EPOCH" in '' | *[!0-9]*) die "SOURCE_DATE_EPOCH must be a non-negative integer" ;; esac
tar --version | grep -q 'GNU tar' || die "GNU tar is required for reproducible packages"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
stage_payload "$WORK/stage"
install -d -m 0755 "$OUTPUT_DIR"
ARTIFACT="skillfs-$VERSION-$TARGET_OS-$TARGET_ARCH.tar.gz"
LC_ALL=C tar --sort=name --mtime="@$EPOCH" --owner=0 --group=0 --numeric-owner \
    --hard-dereference --format=gnu -C "$WORK/stage" -cf - . | gzip -n -9 > "$WORK/$ARTIFACT"
mv "$WORK/$ARTIFACT" "$OUTPUT_DIR/$ARTIFACT"
printf '%s\n' "$OUTPUT_DIR/$ARTIFACT"
