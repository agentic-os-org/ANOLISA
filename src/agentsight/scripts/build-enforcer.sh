#!/bin/sh

set -eu

# Only the verified executable path is returned to command-substitution callers.
exec 3>&1 1>&2

ACTPLANE_REPOSITORY="https://github.com/eunomia-bpf/ActPlane.git"
ACTPLANE_REVISION="a62e5d9d96f91101cda019519053e950d532380a"
ACTPLANE_BASE_BPF_LIB_BLOB="9bcefcdca83b89635788beaf8de15f33252427bb"
ACTPLANE_POST_0001_BPF_LIB_BLOB="f4c0598596a5134725cc1e2fd27da4a5f6a16cdd"
ACTPLANE_POST_0002_BPF_LIB_BLOB="6ddf254640e41c227a8e6d794cef247f2705bd26"
ACTPLANE_POST_0003_BPF_LIB_BLOB="9aa60178ba61a6ad0723b1fe01e823ee94ee742d"
ACTPLANE_POST_0004_BPF_LIB_BLOB="e1bca6268e0cca0a2d4aa59cc807592f65671a01"
ACTPLANE_POST_0005_BPF_LIB_BLOB="efe99bacf1f50ec388e35542aa0210b74c9ac970"
ACTPLANE_POST_0007_BPF_LIB_BLOB="1f7208a5d81ce822ac6ddc25b4c126d1ac96c891"
ACTPLANE_POST_0008_BPF_LIB_BLOB="d76db22d5517abf3c5b43d5d30fe11d641d4c805"
ACTPLANE_POST_0009_BPF_LIB_BLOB="450b8c3035bb66602f5b946da7dc4af72cdc5202"
ACTPLANE_POST_0010_BPF_LIB_BLOB="50745a8aa253c912bf31e0297e5518a925ff2f3f"
ACTPLANE_POST_0011_BPF_LIB_BLOB="14ed2e00223320b356fef558fa1ad11eac1389ad"
ACTPLANE_POST_0012_BPF_LIB_BLOB="4397955eb60f319044a652073903fd2631e95e58"
ACTPLANE_PATCHED_BPF_LIB_BLOB="f7346241a78859789df322d095032d60c240ae14"
ACTPLANE_BASE_BPF_CARGO_BLOB="dd223632e640b23873f29442ca244bb67490f47e"
ACTPLANE_POST_0012_BPF_CARGO_BLOB="dbd1fc9ad1d9a36be1002d8b21b7eb65cd3a9b5d"
ACTPLANE_PATCHED_BPF_CARGO_BLOB="3a727d4db4e32cf00e6a1b8e56a2f744660a5b95"
ACTPLANE_BASE_BPF_BUILD_BLOB="ae2345ecd26bbf47a6f7dae228ed08ec7e83bcbc"
ACTPLANE_POST_0012_BPF_BUILD_BLOB="c3ba506d246d3139b8ee148d942db6ba4159b1b9"
ACTPLANE_PATCHED_BPF_BUILD_BLOB="5afc700b0d50f7fb6e543ba2130b2208ffc1ecf0"
ACTPLANE_BASE_BPF_MAKEFILE_BLOB="eddb4267ba5a10e7f94ad64f19323040368813c1"
ACTPLANE_PATCHED_BPF_MAKEFILE_BLOB="b354320bf25dacc72af1a60419f81ea0a173eb1f"
ACTPLANE_STAGED_BPF_LIB_BLOB="8e5bb794cdcee2758e076454ee8719e58b452685"
ACTPLANE_STAGED_PID_TREE_MEMBERSHIP_BLOB="a9899342aebe96e9ac42993741e830f1dcbdc329"
ACTPLANE_STAGED_PID_TREE_POLICY_BLOB="f685061889ff6b1ba6cb1666161d60a97dd64566"
ACTPLANE_STAGED_PROCESS_SOURCE_BLOB="85ac43454b5963c3517110164de05160ba1b9603"
ACTPLANE_STAGED_X86_64_PID_TREE_BPF_BLOB="bfd89db1fd161b81c0aabb4382019fd4b537bd81"
ACTPLANE_STAGED_AARCH64_PID_TREE_BPF_BLOB="e6e1f1d19df8f1bf5932ad8d36015223c70d7f48"
ACTPLANE_STAGED_FILE_PROTECTION_GENERATION_BLOB="b92b9f26d9831f8d06676f71f8eb7e220fa782e5"
ACTPLANE_STAGED_FILE_PROTECTION_GENERATION_TESTS_BLOB="3e3543dff9a498860029c680cbf6396f63144146"
ACTPLANE_STAGED_FILE_PROTECTION_MAP_WRITER_BLOB="045357084756cfe0dd04e1be27aa4419efe6db5b"
ACTPLANE_STAGED_FILE_PROTECTION_PINNED_MAPS_BLOB="ea7b633428af01a056f55436e77a85b3176f14f9"
ACTPLANE_STAGED_PROCESS_ADOPTION_BLOB="7c58ff5beb88e0bd64ec4de22729c56ee0c1a4f4"
ACTPLANE_STAGED_BPF_BUILD_BLOB="06945a8cc5f4d4db3c6e882203671036169a4915"
ACTPLANE_PATCHED_TARGET_IDENTITY_RUST_BLOB="9fc5e88912c9e57294a764c58b1bc9147eae3584"
ACTPLANE_STAGED_TARGET_IDENTITY_RUST_BLOB="d138d1d79b102c2e2be0d5e52cb89c9af492be17"
ACTPLANE_STAGED_TARGET_IDENTITY_C_BLOB="ff8025973dd72060d4dec1967c695717da3aa005"
ACTPLANE_STAGED_FILE_READ_GUARD_BLOB="98b5d2b10f2ff6a14afa41d6e5d34926502bde61"
ACTPLANE_STAGED_X86_64_PREBUILT_BPF_BLOB="bd275d1ade38fb18ad00d1f6d5eea023c475b008"
ACTPLANE_STAGED_X86_64_INODE_BPF_BLOB="33927070215f93c51ef0ce161057d8b729f678a2"
ACTPLANE_STAGED_X86_64_TARGET_IDENTITY_BPF_BLOB="6676923b18e0e55574dcabd7a529c42f311ec1cf"
ACTPLANE_STAGED_AARCH64_PREBUILT_BPF_BLOB="773301a41551c9f9b71b72ed16bad61b645e157b"
ACTPLANE_STAGED_AARCH64_INODE_BPF_BLOB="abbc021adc3b07c3f0f4b1f544681e6e2c21f931"
ACTPLANE_STAGED_AARCH64_TARGET_IDENTITY_BPF_BLOB="09d36a7dd3fcd948b4441c21a036d8f49b78ba7c"
ACTPLANE_PREBUILT_BPF_BLOB="0ef15841f84be784774024ad844e70bc6124a753"

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
AGENTSIGHT_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
PATCH_DIR="$AGENTSIGHT_ROOT/patches/actplane"
PATCH_0001_FILE="$PATCH_DIR/0001-add-file-enforcement-profile.patch"
PATCH_0002_FILE="$PATCH_DIR/0002-bound-pinned-event-handoff.patch"
PATCH_0003_FILE="$PATCH_DIR/0003-add-credential-exfiltration-hooks.patch"
PATCH_0004_FILE="$PATCH_DIR/0004-add-config-blob-size-guard.patch"
PATCH_0005_FILE="$PATCH_DIR/0005-add-agent-file-guard-profile.patch"
PATCH_0006_FILE="$PATCH_DIR/0006-add-inode-guard-map.patch"
PATCH_0007_FILE="$PATCH_DIR/0007-dedicated-drain-trigger.patch"
PATCH_0008_FILE="$PATCH_DIR/0008-clean-stale-pin-root.patch"
PATCH_0009_FILE="$PATCH_DIR/0009-migrate-session-tree.patch"
PATCH_0010_FILE="$PATCH_DIR/0010-support-legacy-kernel-runtime.patch"
PATCH_0011_FILE="$PATCH_DIR/0011-gate-blocking-on-active-lsm.patch"
PATCH_0012_FILE="$PATCH_DIR/0012-capture-kernel-control-identity.patch"
PATCH_0013_FILE="$PATCH_DIR/0013-resolve-target-kernel-identity.patch"
CARGO=${CARGO:-cargo}

# An explicit target is opt-in; native callers retain their existing behavior.
case "$#" in
    0) BUILD_TARGET=$(rustc -vV | sed -n 's/^host: //p') ;;
    2)
        [ "$1" = --target ] || { echo 'usage: build-enforcer.sh [--target TARGET]' >&2; exit 1; }
        BUILD_TARGET=$2
        case "$BUILD_TARGET" in
            x86_64-unknown-linux-gnu | aarch64-unknown-linux-gnu) ;;
            *) echo "unsupported enforcer target: $BUILD_TARGET" >&2; exit 1 ;;
        esac
        ;;
    *) echo 'usage: build-enforcer.sh [--target TARGET]' >&2; exit 1 ;;
esac
# The committed objects embed target-specific syscall numbers, so the payload
# follows the build target instead of the host.
case "$BUILD_TARGET" in
    x86_64-unknown-linux-gnu)
        BPF_TARGET_ARCH=x86_64
        ACTPLANE_STAGED_PREBUILT_BPF_BLOB=$ACTPLANE_STAGED_X86_64_PREBUILT_BPF_BLOB
        ACTPLANE_STAGED_INODE_BPF_BLOB=$ACTPLANE_STAGED_X86_64_INODE_BPF_BLOB
        ACTPLANE_STAGED_TARGET_IDENTITY_BPF_BLOB=$ACTPLANE_STAGED_X86_64_TARGET_IDENTITY_BPF_BLOB
        ACTPLANE_STAGED_PID_TREE_BPF_BLOB=$ACTPLANE_STAGED_X86_64_PID_TREE_BPF_BLOB
        ;;
    aarch64-unknown-linux-gnu)
        BPF_TARGET_ARCH=aarch64
        ACTPLANE_STAGED_PREBUILT_BPF_BLOB=$ACTPLANE_STAGED_AARCH64_PREBUILT_BPF_BLOB
        ACTPLANE_STAGED_INODE_BPF_BLOB=$ACTPLANE_STAGED_AARCH64_INODE_BPF_BLOB
        ACTPLANE_STAGED_TARGET_IDENTITY_BPF_BLOB=$ACTPLANE_STAGED_AARCH64_TARGET_IDENTITY_BPF_BLOB
        ACTPLANE_STAGED_PID_TREE_BPF_BLOB=$ACTPLANE_STAGED_AARCH64_PID_TREE_BPF_BLOB
        ;;
    *) echo "unsupported enforcer target: $BUILD_TARGET" >&2; exit 1 ;;
esac

DECLARED_REVISION_COUNT=$(grep -F -c "rev = \"$ACTPLANE_REVISION\"" "$AGENTSIGHT_ROOT/Cargo.toml" || true)
if [ "$DECLARED_REVISION_COUNT" -ne 2 ]; then
    echo "ActPlane build revision does not match both workspace dependencies" >&2
    echo "Update build-enforcer.sh and the compatibility patch together." >&2
    exit 1
fi

# CARGO_TARGET_DIR selects only a parent, never the actual Cargo output directory.
TARGET_ROOT=${CARGO_TARGET_DIR:-$AGENTSIGHT_ROOT/target}
if [ -n "${CARGO_BUILD_TARGET:-}" ]; then
    echo "CARGO_BUILD_TARGET is not supported; use build-enforcer.sh --target instead" >&2
    exit 1
fi
if [ -n "${ACTPLANE_SOURCE_DIR:-}" ]; then
    SOURCE_DIR=$ACTPLANE_SOURCE_DIR
else
    SOURCE_DIR="$TARGET_ROOT/actplane-src/$ACTPLANE_REVISION"
fi

if [ "${ACTPLANE_REBUILD_BPF+x}" = x ]; then
    echo "ACTPLANE_REBUILD_BPF is not allowed for the attested enforcer build" >&2
    exit 1
fi
if [ "${ACTPLANE_PID_TREE_VALIDATION_OBJECT+x}" = x ]; then
    echo "ACTPLANE_PID_TREE_VALIDATION_OBJECT is not allowed for the attested enforcer build" >&2
    exit 1
fi
if ! command -v flock >/dev/null 2>&1 || ! command -v realpath >/dev/null 2>&1; then
    echo "flock and realpath are required to protect the shared ActPlane source cache" >&2
    exit 1
fi
mkdir -p "$(dirname -- "$SOURCE_DIR")"
if [ -e "$SOURCE_DIR" ]; then
    SOURCE_DIR=$(realpath "$SOURCE_DIR")
else
    SOURCE_PARENT=$(realpath "$(dirname -- "$SOURCE_DIR")")
    SOURCE_DIR="$SOURCE_PARENT/$(basename -- "$SOURCE_DIR")"
fi
LOCK_FILE="$SOURCE_DIR.agentsight.lock"
exec 9>"$LOCK_FILE"
flock 9

# Reuse the cached source only if it can be reset to the pinned revision.
# A cached shallow clone whose objects were advanced to a newer upstream tip
# (CI cache reuse) cannot re-fetch the older pinned SHA in place -- the server
# rejects it with "upload-pack: not our ref". In that case discard the cache
# and perform a fresh shallow clone, which fetches the pinned SHA cleanly.
if [ -d "$SOURCE_DIR/.git" ]; then
    if git -C "$SOURCE_DIR" checkout -q --detach "$ACTPLANE_REVISION" 2>/dev/null; then
        # Drop any leftover applied patches / untracked files from a prior run
        # so the attestation starts from a pristine pinned tree.
        git -C "$SOURCE_DIR" reset -q --hard "$ACTPLANE_REVISION"
        git -C "$SOURCE_DIR" clean -qfd
    else
        rm -rf "$SOURCE_DIR"
    fi
fi

if [ ! -d "$SOURCE_DIR/.git" ]; then
    INCOMPLETE_DIR="$SOURCE_DIR.incomplete.$$"
    trap 'rm -rf "$INCOMPLETE_DIR"' EXIT HUP INT TERM
    git init -q "$INCOMPLETE_DIR"
    git -C "$INCOMPLETE_DIR" remote add origin "$ACTPLANE_REPOSITORY"
    git -C "$INCOMPLETE_DIR" fetch --depth 1 origin "$ACTPLANE_REVISION"
    git -C "$INCOMPLETE_DIR" checkout -q --detach FETCH_HEAD
    mv "$INCOMPLETE_DIR" "$SOURCE_DIR"
    trap - EXIT HUP INT TERM
fi

if ! ACTUAL_REVISION=$(git -C "$SOURCE_DIR" rev-parse HEAD 2>/dev/null); then
    echo "ActPlane source cache is incomplete: $SOURCE_DIR" >&2
    echo "Remove that directory and retry." >&2
    exit 1
fi
if [ "$ACTUAL_REVISION" != "$ACTPLANE_REVISION" ]; then
    echo "ActPlane source revision mismatch: expected $ACTPLANE_REVISION, got $ACTUAL_REVISION" >&2
    exit 1
fi

UNEXPECTED_TRACKED=$(git -C "$SOURCE_DIR" diff --name-only --ignore-submodules=all \
    "$ACTPLANE_REVISION" -- . | grep -Ev '^bpf/(Cargo\.toml|src/lib\.rs|build\.rs|Makefile)$' || true)
UNEXPECTED_UNTRACKED=$(git -C "$SOURCE_DIR" ls-files --others --exclude-standard \
    | grep -Ev '^(\.cargo-ok|bpf/(src/target_identity\.rs|target_identity\.bpf\.c|prebuilt/(x86_64|aarch64)/target_identity\.bpf\.o))$' || true)
UNEXPECTED_IGNORED=$(git -C "$SOURCE_DIR" ls-files --others --ignored --exclude-standard || true)
DIRTY_SUBMODULES=$(git -C "$SOURCE_DIR" submodule status --recursive \
    | grep -E '^[+U]' || true)
if [ -n "$UNEXPECTED_TRACKED" ] || [ -n "$UNEXPECTED_UNTRACKED" ] \
    || [ -n "$UNEXPECTED_IGNORED" ] || [ -n "$DIRTY_SUBMODULES" ]; then
    echo "ActPlane source contains changes outside the reviewed patch queue" >&2
    printf '%s\n%s\n%s\n%s\n' "$UNEXPECTED_TRACKED" "$UNEXPECTED_UNTRACKED" \
        "$UNEXPECTED_IGNORED" "$DIRTY_SUBMODULES" >&2
    exit 1
fi

ACTUAL_PREBUILT_BPF_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/prebuilt/process.bpf.o)
if [ "$ACTUAL_PREBUILT_BPF_BLOB" != "$ACTPLANE_PREBUILT_BPF_BLOB" ]; then
    echo "ActPlane prebuilt BPF object failed source attestation" >&2
    exit 1
fi

ACTUAL_BPF_CARGO_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/Cargo.toml)
ACTUAL_BPF_BUILD_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/build.rs)
ACTUAL_BPF_MAKEFILE_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/Makefile)
if [ "$ACTUAL_BPF_CARGO_BLOB" != "$ACTPLANE_BASE_BPF_CARGO_BLOB" ] \
    && [ "$ACTUAL_BPF_CARGO_BLOB" != "$ACTPLANE_POST_0012_BPF_CARGO_BLOB" ] \
    && [ "$ACTUAL_BPF_CARGO_BLOB" != "$ACTPLANE_PATCHED_BPF_CARGO_BLOB" ]; then
    echo "ActPlane BPF Cargo manifest failed source attestation" >&2
    exit 1
fi
if [ "$ACTUAL_BPF_BUILD_BLOB" != "$ACTPLANE_BASE_BPF_BUILD_BLOB" ] \
    && [ "$ACTUAL_BPF_BUILD_BLOB" != "$ACTPLANE_POST_0012_BPF_BUILD_BLOB" ] \
    && [ "$ACTUAL_BPF_BUILD_BLOB" != "$ACTPLANE_PATCHED_BPF_BUILD_BLOB" ]; then
    echo "ActPlane BPF build script failed source attestation" >&2
    exit 1
fi
if [ "$ACTUAL_BPF_MAKEFILE_BLOB" != "$ACTPLANE_BASE_BPF_MAKEFILE_BLOB" ] \
    && [ "$ACTUAL_BPF_MAKEFILE_BLOB" != "$ACTPLANE_PATCHED_BPF_MAKEFILE_BLOB" ]; then
    echo "ActPlane BPF Makefile failed source attestation" >&2
    exit 1
fi

ACTUAL_BPF_LIB_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/lib.rs)
# Zero-context patches keep nested diffs whitespace-clean; exact input-blob
# checks above prevent them from applying to any unreviewed source state.
if [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_BASE_BPF_LIB_BLOB" ]; then
    for patch_file in \
        "$PATCH_0001_FILE" \
        "$PATCH_0002_FILE" \
        "$PATCH_0003_FILE" \
        "$PATCH_0004_FILE" \
        "$PATCH_0005_FILE" \
        "$PATCH_0006_FILE" \
        "$PATCH_0007_FILE" \
        "$PATCH_0008_FILE" \
        "$PATCH_0009_FILE" \
        "$PATCH_0010_FILE" \
        "$PATCH_0011_FILE" \
        "$PATCH_0012_FILE" \
        "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0001_BPF_LIB_BLOB" ]; then
    for patch_file in "$PATCH_0002_FILE" "$PATCH_0003_FILE" "$PATCH_0004_FILE" "$PATCH_0005_FILE" "$PATCH_0006_FILE" "$PATCH_0007_FILE" "$PATCH_0008_FILE" "$PATCH_0009_FILE" "$PATCH_0010_FILE" "$PATCH_0011_FILE" "$PATCH_0012_FILE" "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0002_BPF_LIB_BLOB" ]; then
    for patch_file in "$PATCH_0003_FILE" "$PATCH_0004_FILE" "$PATCH_0005_FILE" "$PATCH_0006_FILE" "$PATCH_0007_FILE" "$PATCH_0008_FILE" "$PATCH_0009_FILE" "$PATCH_0010_FILE" "$PATCH_0011_FILE" "$PATCH_0012_FILE" "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0003_BPF_LIB_BLOB" ]; then
    for patch_file in "$PATCH_0004_FILE" "$PATCH_0005_FILE" "$PATCH_0006_FILE" "$PATCH_0007_FILE" "$PATCH_0008_FILE" "$PATCH_0009_FILE" "$PATCH_0010_FILE" "$PATCH_0011_FILE" "$PATCH_0012_FILE" "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0004_BPF_LIB_BLOB" ]; then
    for patch_file in "$PATCH_0005_FILE" "$PATCH_0006_FILE" "$PATCH_0007_FILE" "$PATCH_0008_FILE" "$PATCH_0009_FILE" "$PATCH_0010_FILE" "$PATCH_0011_FILE" "$PATCH_0012_FILE" "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0005_BPF_LIB_BLOB" ]; then
    for patch_file in "$PATCH_0006_FILE" "$PATCH_0007_FILE" "$PATCH_0008_FILE" "$PATCH_0009_FILE" "$PATCH_0010_FILE" "$PATCH_0011_FILE" "$PATCH_0012_FILE" "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0007_BPF_LIB_BLOB" ]; then
    for patch_file in "$PATCH_0008_FILE" "$PATCH_0009_FILE" "$PATCH_0010_FILE" "$PATCH_0011_FILE" "$PATCH_0012_FILE" "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0008_BPF_LIB_BLOB" ]; then
    for patch_file in "$PATCH_0009_FILE" "$PATCH_0010_FILE" "$PATCH_0011_FILE" "$PATCH_0012_FILE" "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0009_BPF_LIB_BLOB" ]; then
    for patch_file in "$PATCH_0010_FILE" "$PATCH_0011_FILE" "$PATCH_0012_FILE" "$PATCH_0013_FILE"; do
        git -C "$SOURCE_DIR" apply --unidiff-zero --check "$patch_file"
        git -C "$SOURCE_DIR" apply --unidiff-zero "$patch_file"
    done
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0010_BPF_LIB_BLOB" ]; then
    git -C "$SOURCE_DIR" apply --unidiff-zero --check "$PATCH_0011_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero "$PATCH_0011_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero --check "$PATCH_0012_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero "$PATCH_0012_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero --check "$PATCH_0013_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero "$PATCH_0013_FILE"
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0011_BPF_LIB_BLOB" ]; then
    git -C "$SOURCE_DIR" apply --unidiff-zero --check "$PATCH_0012_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero "$PATCH_0012_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero --check "$PATCH_0013_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero "$PATCH_0013_FILE"
elif [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_POST_0012_BPF_LIB_BLOB" ]; then
    git -C "$SOURCE_DIR" apply --unidiff-zero --check "$PATCH_0013_FILE"
    git -C "$SOURCE_DIR" apply --unidiff-zero "$PATCH_0013_FILE"
elif [ "$ACTUAL_BPF_LIB_BLOB" != "$ACTPLANE_PATCHED_BPF_LIB_BLOB" ]; then
    echo "ActPlane BPF loader does not match the pinned revision or reviewed patch queue" >&2
    exit 1
fi

ACTUAL_BPF_LIB_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/lib.rs)
ACTUAL_BPF_CARGO_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/Cargo.toml)
ACTUAL_BPF_BUILD_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/build.rs)
ACTUAL_BPF_MAKEFILE_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/Makefile)
ACTUAL_TARGET_IDENTITY_RUST_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/target_identity.rs)
ACTUAL_TARGET_IDENTITY_C_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/target_identity.bpf.c)
if [ "$ACTUAL_BPF_LIB_BLOB" != "$ACTPLANE_PATCHED_BPF_LIB_BLOB" ] \
    || [ "$ACTUAL_BPF_CARGO_BLOB" != "$ACTPLANE_PATCHED_BPF_CARGO_BLOB" ] \
    || [ "$ACTUAL_BPF_BUILD_BLOB" != "$ACTPLANE_PATCHED_BPF_BUILD_BLOB" ] \
    || [ "$ACTUAL_BPF_MAKEFILE_BLOB" != "$ACTPLANE_PATCHED_BPF_MAKEFILE_BLOB" ] \
    || [ "$ACTUAL_TARGET_IDENTITY_RUST_BLOB" != "$ACTPLANE_PATCHED_TARGET_IDENTITY_RUST_BLOB" ] \
    || [ "$ACTUAL_TARGET_IDENTITY_C_BLOB" != "$ACTPLANE_STAGED_TARGET_IDENTITY_C_BLOB" ]; then
    echo "ActPlane compatibility patch result failed source attestation" >&2
    exit 1
fi

# Kernel-side changes live in this repository and ship as three reviewed
# prebuilt objects: the full variant for kernels that permit bpf_d_path in LSM
# hooks, the inode/mailbox variant for legacy kernels, and the target identity
# task iterator. Pin all three by hash so the attested enforcer embeds exactly
# the reviewed bytes. The C sources and
# Makefile are copied alongside for auditability; ACTPLANE_REBUILD_BPF remains
# forbidden for this release build.
VENDORED_ENGINE_DIR="$AGENTSIGHT_ROOT/crates/ebpf-ifc-engine"
VENDORED_PREBUILT_DIR="$VENDORED_ENGINE_DIR/prebuilt/$BPF_TARGET_ARCH"
STAGED_PREBUILT_DIR="$SOURCE_DIR/bpf/prebuilt/$BPF_TARGET_ARCH"
verify_pid_tree_payload() {
    local engine=$1 objects=$2
    [ "$(git -C "$engine" hash-object process.bpf.c)" = "$ACTPLANE_STAGED_PROCESS_SOURCE_BLOB" ] &&
    [ "$(git -C "$engine" hash-object pid_tree_membership.bpf.h)" = "$ACTPLANE_STAGED_PID_TREE_MEMBERSHIP_BLOB" ] &&
    [ "$(git -C "$engine" hash-object src/pid_tree_policy.rs)" = "$ACTPLANE_STAGED_PID_TREE_POLICY_BLOB" ] &&
    [ "$(git -C "$engine" hash-object "$objects/process-pid-tree.bpf.o")" = "$ACTPLANE_STAGED_PID_TREE_BPF_BLOB" ]
}
if ! verify_pid_tree_payload "$VENDORED_ENGINE_DIR" "$VENDORED_PREBUILT_DIR"; then
    echo 'PID tree payload failed source attestation' >&2
    exit 1
fi
STAGED_BPF_BUILD_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/build.rs")
STAGED_BPF_LIB_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/src/lib.rs")
STAGED_GENERATION_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/src/file_protection_generation.rs")
STAGED_GENERATION_TESTS_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/src/file_protection_generation_tests.rs")
STAGED_MAP_WRITER_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/src/file_protection_map_writer.rs")
STAGED_PINNED_MAPS_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/src/file_protection_pinned_maps.rs")
STAGED_ADOPTION_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/src/process_adoption.rs")
STAGED_TARGET_IDENTITY_RUST_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/src/target_identity.rs")
STAGED_TARGET_IDENTITY_C_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/target_identity.bpf.c")
STAGED_FILE_READ_GUARD_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_ENGINE_DIR/file_read_guard.bpf.h")
STAGED_PREBUILT_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_PREBUILT_DIR/process.bpf.o")
STAGED_INODE_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_PREBUILT_DIR/process-inode-only.bpf.o")
STAGED_TARGET_IDENTITY_BLOB=$(git -C "$AGENTSIGHT_ROOT" hash-object "$VENDORED_PREBUILT_DIR/target_identity.bpf.o")
if [ "$STAGED_BPF_BUILD_BLOB" != "$ACTPLANE_STAGED_BPF_BUILD_BLOB" ] \
    || [ "$STAGED_BPF_LIB_BLOB" != "$ACTPLANE_STAGED_BPF_LIB_BLOB" ] \
    || [ "$STAGED_GENERATION_BLOB" != "$ACTPLANE_STAGED_FILE_PROTECTION_GENERATION_BLOB" ] \
    || [ "$STAGED_GENERATION_TESTS_BLOB" != "$ACTPLANE_STAGED_FILE_PROTECTION_GENERATION_TESTS_BLOB" ] \
    || [ "$STAGED_MAP_WRITER_BLOB" != "$ACTPLANE_STAGED_FILE_PROTECTION_MAP_WRITER_BLOB" ] \
    || [ "$STAGED_PINNED_MAPS_BLOB" != "$ACTPLANE_STAGED_FILE_PROTECTION_PINNED_MAPS_BLOB" ] \
    || [ "$STAGED_ADOPTION_BLOB" != "$ACTPLANE_STAGED_PROCESS_ADOPTION_BLOB" ] \
    || [ "$STAGED_TARGET_IDENTITY_RUST_BLOB" != "$ACTPLANE_STAGED_TARGET_IDENTITY_RUST_BLOB" ] \
    || [ "$STAGED_TARGET_IDENTITY_C_BLOB" != "$ACTPLANE_STAGED_TARGET_IDENTITY_C_BLOB" ] \
    || [ "$STAGED_FILE_READ_GUARD_BLOB" != "$ACTPLANE_STAGED_FILE_READ_GUARD_BLOB" ] \
    || [ "$STAGED_PREBUILT_BLOB" != "$ACTPLANE_STAGED_PREBUILT_BPF_BLOB" ] \
    || [ "$STAGED_INODE_BLOB" != "$ACTPLANE_STAGED_INODE_BPF_BLOB" ] \
    || [ "$STAGED_TARGET_IDENTITY_BLOB" != "$ACTPLANE_STAGED_TARGET_IDENTITY_BPF_BLOB" ]; then
    echo "vendored ebpf-ifc-engine sources or prebuilt objects failed source attestation" >&2
    exit 1
fi
for engine_file in process.bpf.c target_identity.bpf.c process.h file_read_guard.bpf.h pid_tree_membership.bpf.h taint.h taint_engine.bpf.h capability.bpf.h channel.bpf.h; do
    cp "$VENDORED_ENGINE_DIR/$engine_file" "$SOURCE_DIR/bpf/$engine_file"
done
for engine_file in lib.rs target_identity.rs file_protection_generation.rs file_protection_generation_tests.rs file_protection_map_writer.rs file_protection_pinned_maps.rs process_adoption.rs pid_tree_policy.rs; do
    cp "$VENDORED_ENGINE_DIR/src/$engine_file" "$SOURCE_DIR/bpf/src/$engine_file"
done
cp "$VENDORED_ENGINE_DIR/build.rs" "$SOURCE_DIR/bpf/build.rs"
mkdir -p "$STAGED_PREBUILT_DIR"
cp "$VENDORED_PREBUILT_DIR/process.bpf.o" "$STAGED_PREBUILT_DIR/process.bpf.o"
cp "$VENDORED_PREBUILT_DIR/process-inode-only.bpf.o" \
    "$STAGED_PREBUILT_DIR/process-inode-only.bpf.o"
cp "$VENDORED_PREBUILT_DIR/target_identity.bpf.o" \
    "$STAGED_PREBUILT_DIR/target_identity.bpf.o"
cp "$VENDORED_PREBUILT_DIR/process-pid-tree.bpf.o" "$STAGED_PREBUILT_DIR/process-pid-tree.bpf.o"

SOURCE_DIR=$(CDPATH= cd -- "$SOURCE_DIR" && pwd)
mkdir -p "$TARGET_ROOT"
TARGET_ROOT=$(realpath "$TARGET_ROOT")
PRIVATE_DIR=$(mktemp -d "$TARGET_ROOT/enforcer.XXXXXXXXXX")
trap 'rm -rf "$PRIVATE_DIR"' EXIT
trap 'exit 1' HUP INT TERM
PRIVATE_TARGET="$PRIVATE_DIR/target"
cd "$AGENTSIGHT_ROOT"
# An explicit target also overrides build.target in Cargo configuration.
CARGO_TARGET_DIR="$PRIVATE_TARGET" "$CARGO" build --release -p agentsight-enforcer \
    --target-dir "$PRIVATE_TARGET" --target "$BUILD_TARGET" \
    --no-default-features --features actplane \
    --config "patch.\"$ACTPLANE_REPOSITORY\".ebpf-ifc-engine.path=\"$SOURCE_DIR/bpf\""

ACTUAL_BPF_LIB_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/lib.rs)
ACTUAL_GENERATION_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/file_protection_generation.rs)
ACTUAL_GENERATION_TESTS_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/file_protection_generation_tests.rs)
ACTUAL_MAP_WRITER_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/file_protection_map_writer.rs)
ACTUAL_PINNED_MAPS_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/file_protection_pinned_maps.rs)
ACTUAL_ADOPTION_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/process_adoption.rs)
ACTUAL_TARGET_IDENTITY_RUST_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/src/target_identity.rs)
ACTUAL_TARGET_IDENTITY_C_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/target_identity.bpf.c)
ACTUAL_FILE_READ_GUARD_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/file_read_guard.bpf.h)
ACTUAL_BPF_CARGO_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/Cargo.toml)
ACTUAL_BPF_BUILD_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/build.rs)
ACTUAL_BPF_MAKEFILE_BLOB=$(git -C "$SOURCE_DIR" hash-object bpf/Makefile)
if [ "$ACTUAL_BPF_LIB_BLOB" != "$ACTPLANE_STAGED_BPF_LIB_BLOB" ] \
    || [ "$ACTUAL_GENERATION_BLOB" != "$ACTPLANE_STAGED_FILE_PROTECTION_GENERATION_BLOB" ] \
    || [ "$ACTUAL_GENERATION_TESTS_BLOB" != "$ACTPLANE_STAGED_FILE_PROTECTION_GENERATION_TESTS_BLOB" ] \
    || [ "$ACTUAL_MAP_WRITER_BLOB" != "$ACTPLANE_STAGED_FILE_PROTECTION_MAP_WRITER_BLOB" ] \
    || [ "$ACTUAL_PINNED_MAPS_BLOB" != "$ACTPLANE_STAGED_FILE_PROTECTION_PINNED_MAPS_BLOB" ] \
    || [ "$ACTUAL_ADOPTION_BLOB" != "$ACTPLANE_STAGED_PROCESS_ADOPTION_BLOB" ] \
    || [ "$ACTUAL_TARGET_IDENTITY_RUST_BLOB" != "$ACTPLANE_STAGED_TARGET_IDENTITY_RUST_BLOB" ] \
    || [ "$ACTUAL_TARGET_IDENTITY_C_BLOB" != "$ACTPLANE_STAGED_TARGET_IDENTITY_C_BLOB" ] \
    || [ "$ACTUAL_FILE_READ_GUARD_BLOB" != "$ACTPLANE_STAGED_FILE_READ_GUARD_BLOB" ] \
    || [ "$ACTUAL_BPF_CARGO_BLOB" != "$ACTPLANE_PATCHED_BPF_CARGO_BLOB" ] \
    || [ "$ACTUAL_BPF_BUILD_BLOB" != "$ACTPLANE_STAGED_BPF_BUILD_BLOB" ] \
    || [ "$ACTUAL_BPF_MAKEFILE_BLOB" != "$ACTPLANE_PATCHED_BPF_MAKEFILE_BLOB" ]; then
    echo "attested ActPlane sources mutated during the build" >&2
    exit 1
fi

if ! verify_pid_tree_payload "$SOURCE_DIR/bpf" "$STAGED_PREBUILT_DIR"; then
    echo 'attested PID tree payload mutated during the build' >&2
    exit 1
fi

# Artifact-level assertion: the objects embedded by the enforcer must still be
# the pinned files after the build.
STAGED_BLOB=$(git -C "$SOURCE_DIR" hash-object "$STAGED_PREBUILT_DIR/process.bpf.o")
STAGED_INODE_BLOB=$(git -C "$SOURCE_DIR" hash-object "$STAGED_PREBUILT_DIR/process-inode-only.bpf.o")
STAGED_TARGET_IDENTITY_BLOB=$(git -C "$SOURCE_DIR" hash-object "$STAGED_PREBUILT_DIR/target_identity.bpf.o")
if [ "$STAGED_BLOB" != "$ACTPLANE_STAGED_PREBUILT_BPF_BLOB" ] \
    || [ "$STAGED_INODE_BLOB" != "$ACTPLANE_STAGED_INODE_BPF_BLOB" ] \
    || [ "$STAGED_TARGET_IDENTITY_BLOB" != "$ACTPLANE_STAGED_TARGET_IDENTITY_BPF_BLOB" ]; then
    echo "attested prebuilt objects mutated during the build" >&2
    exit 1
fi

ENFORCER_BIN="$PRIVATE_DIR/agentsight-enforcer"
python3 - "$PRIVATE_TARGET/$BUILD_TARGET/release/agentsight-enforcer" "$ENFORCER_BIN" \
    "$STAGED_PREBUILT_DIR/process.bpf.o" \
    "$STAGED_PREBUILT_DIR/process-inode-only.bpf.o" \
    "$STAGED_PREBUILT_DIR/target_identity.bpf.o" \
    "$STAGED_PREBUILT_DIR/process-pid-tree.bpf.o" <<'PY'
import hashlib
import pathlib
import sys

# Verify, publish and hash the same buffer; never reopen Cargo's executable.
binary = pathlib.Path(sys.argv[1]).read_bytes()
for object_path in sys.argv[3:]:
    path = pathlib.Path(object_path)
    if path.read_bytes() not in binary:
        raise SystemExit(f"attested BPF object is not embedded in {sys.argv[1]}: {path}")
output = pathlib.Path(sys.argv[2])
output.write_bytes(binary)
output.chmod(0o500)
receipt = pathlib.Path(str(output) + ".sha256")
receipt.write_text(hashlib.sha256(binary).hexdigest() + "\n", encoding="ascii")
receipt.chmod(0o400)
PY

rm -rf "$PRIVATE_TARGET"
flock -u 9
exec 9>&-
trap - EXIT HUP INT TERM
printf '%s\n' "$ENFORCER_BIN" >&3
