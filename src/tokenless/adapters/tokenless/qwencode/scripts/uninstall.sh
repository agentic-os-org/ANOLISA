#!/usr/bin/env bash
# uninstall.sh — Remove tokenless plugin from Qwen Code via `qwen extensions uninstall`.
# Without qwen, only remove a verified legacy registration.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qwencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
DRY_RUN="${ANOLISA_DRY_RUN:-0}"

EXTENSION_NAME="tokenless"

QWEN_BIN="${QWEN_BIN:-}"
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"

echo "[${COMPONENT}] Uninstalling ${AGENT} plugin..."

if [ -z "$QWEN_BIN" ]; then
    QWEN_BIN="$(command -v qwen 2>/dev/null || true)"
fi

# Preview before any removal: the CLI path uninstalls the active
# extension and the manual fallback can remove registration files —
# a dry run must leave both in place.
if [ "$DRY_RUN" = "1" ]; then
    if [ -n "$QWEN_BIN" ] && command -v "$QWEN_BIN" &>/dev/null; then
        echo "DRY-RUN: $QWEN_BIN extensions uninstall $EXTENSION_NAME"
    fi
    echo "DRY-RUN: remove verified legacy registration files in ${HOME}/.qwen/extensions/${EXTENSION_NAME} (manual fallback)"
    echo "DRY-RUN: clean ${HOME}/.qwen/extension-enablement.json (manual fallback)"
    exit 0
fi

if [ -n "$QWEN_BIN" ] && command -v "$QWEN_BIN" &>/dev/null; then
    "$QWEN_BIN" extensions uninstall "$EXTENSION_NAME" 2>&1 || true
    # Verify rather than trust: the status above is swallowed because "was not
    # installed" and "refused" are indistinguishable by exit code alone, and the
    # caller deletes the adapter resources as soon as this script returns 0.
    if [ -e "${HOME}/.qwen/extensions/${EXTENSION_NAME}" ] || [ -L "${HOME}/.qwen/extensions/${EXTENSION_NAME}" ]; then
        echo "[${COMPONENT}] ERROR: ${HOME}/.qwen/extensions/${EXTENSION_NAME} is still there after 'extensions uninstall'." >&2
        echo "[${COMPONENT}] ${AGENT} plugin removal is incomplete; re-run this script once the CLI succeeds." >&2
        exit 1
    fi
    echo "[${COMPONENT}] ${AGENT} plugin removed via qwen CLI."
    exit 0
fi

echo "[${COMPONENT}] qwen CLI not found — falling back to manual cleanup."

QWEN_HOME="${HOME}/.qwen"
EXTENSION_DIR="$QWEN_HOME/extensions/$EXTENSION_NAME"

ENABLEMENT_FILE="$QWEN_HOME/extension-enablement.json"

# Validate the registration first, then publish the shared mapping before
# unlinking legacy files. Report each completed step so retries are clear.
remove_legacy_registration() {
    if ! command -v python3 >/dev/null; then
        echo "[${COMPONENT}] Python 3 is required to verify legacy registrations without the Qwen CLI." >&2
        return 1
    fi
    python3 -I - "$EXTENSION_DIR" "$EXTENSION_NAME" "$ENABLEMENT_FILE" "$COMPONENT" <<'PY'
import errno
import json
import os
import stat
import sys
import tempfile
from pathlib import Path


def unique_keys(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate key in extension registration")
    return record


def enablement_without(text, name):
    # Validate the entire document before walking the root members. Copy
    # other extensions verbatim, including nested keys and numeric precision.
    def invalid_constant(value):
        raise ValueError(f"invalid JSON number {value}")

    decoder = json.JSONDecoder(parse_constant=invalid_constant)
    if not isinstance(decoder.decode(text), dict):
        raise ValueError("expected an extension mapping")
    seen = set()
    cut = previous_comma = None
    pos = text.index("{") + 1
    while True:
        member_start = pos
        while text[pos].isspace():
            pos += 1
        if text[pos] == "}":
            break
        key, pos = decoder.raw_decode(text, pos)
        if key in seen:
            raise ValueError(f"duplicate extension key {key!r}")
        seen.add(key)
        pos = text.index(":", pos) + 1
        while text[pos].isspace():
            pos += 1
        _, pos = decoder.raw_decode(text, pos)
        value_end = pos
        while text[pos].isspace():
            pos += 1
        last = text[pos] == "}"
        if key == name:
            # Include the following comma, or the preceding one for the
            # last entry. Keep scanning to reject duplicate root keys.
            if last:
                cut = (previous_comma or member_start, value_end)
            else:
                cut = (member_start, pos + 1)
        if last:
            break
        previous_comma = pos
        pos += 1
    if cut is not None:
        return text[:cut[0]] + text[cut[1]:]
    return None


# Keep this fallback standalone for receipt-based uninstall. Match the
# ownership, ACL and sync ordering of the settings writer in install.sh.
def require_no_macos_acl(fd):
    # Python's Linux xattr APIs do not cover native macOS ACLs. Until those
    # ACLs can be copied safely, refuse to replace a file that has one or to
    # write into a temporary file that inherited one from its directory.
    if sys.platform != 'darwin':
        return
    import ctypes
    try:
        libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
        get_acl = libc.acl_get_fd
        get_acl.argtypes = [ctypes.c_int]
        get_acl.restype = ctypes.c_void_p
        free_acl = libc.acl_free
        free_acl.argtypes = [ctypes.c_void_p]
        free_acl.restype = ctypes.c_int
        ctypes.set_errno(0)
        acl = get_acl(fd)
    except (AttributeError, OSError) as error:
        raise OSError('cannot inspect native macOS ACL: {}'.format(error)) from error
    if acl:
        free_acl(acl)
        raise OSError('native macOS ACL cannot be preserved safely')
    error = ctypes.get_errno()
    # Darwin's acl_get_fd reports ENOENT when the file has no ACL. Treat all
    # other failures, including an unspecified errno, as an unknown policy.
    if error != errno.ENOENT:
        raise OSError('cannot inspect native macOS ACL: {}'.format(
            os.strerror(error) if error else 'no error code'))

def copy_xattrs(source, destination, acl_only):
    # ACL failures must prevent replacement: otherwise access can change.
    # Other attributes are best effort because SELinux and trusted namespaces
    # can reject unprivileged operations even when the file is writable.
    skipped = []
    if not hasattr(os, 'listxattr'):
        return skipped
    try:
        source_attrs = set(os.listxattr(source))
        temp_attrs = set(os.listxattr(destination))
    except OSError as error:
        if error.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
            return skipped
        raise
    for attr in sorted(source_attrs | temp_attrs):
        is_acl = attr in ('system.posix_acl_access', 'system.posix_acl_default')
        if is_acl != acl_only:
            continue
        try:
            if attr not in source_attrs:
                os.removexattr(destination, attr)
            else:
                value = os.getxattr(source, attr)
                if attr not in temp_attrs or os.getxattr(destination, attr) != value:
                    os.setxattr(destination, attr, value)
        except OSError as error:
            if is_acl:
                raise OSError('cannot preserve access control attribute {}: {}'.format(attr, error)) from error
            skipped.append((attr, error))
    return skipped


def clean_enablement(path, name):
    if not path.exists() and not path.is_symlink():
        return
    if not path.is_file():
        sys.exit(f"Expected a regular file at {path}")
    try:
        target = os.path.realpath(str(path))
        updated = enablement_without(Path(target).read_bytes().decode("utf-8"), name)
    except ValueError as error:
        sys.exit(f"Invalid enablement mapping at {path}: {error}")
    if updated is None:
        return
    # Check the effective write permission without truncating the mapping.
    # Replacing a directory entry alone would bypass a read-only file.
    original_fd = os.open(target, os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        original = os.fstat(original_fd)
        require_no_macos_acl(original_fd)
    finally:
        os.close(original_fd)
    if original.st_nlink != 1:
        # Replacing one hard link would leave the others pointing at stale data.
        raise OSError('enablement file has multiple hard links; resolve them before retrying')
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix='.extension-enablement.json.', dir=os.path.dirname(target))
        with os.fdopen(fd, 'wb') as f:
            # Keep the new contents private even if the original owner lacks
            # access and ownership must be transferred before copying the ACL.
            os.fchmod(f.fileno(), 0)
            # A macOS directory can grant access through an inherited ACL even
            # when the temporary file's mode is zero. Check before any data is
            # written, and leave the original intact if that ACL exists.
            require_no_macos_acl(f.fileno())
            f.write(updated.encode('utf-8'))
            f.flush()
            replacement = os.fstat(f.fileno())
            if (replacement.st_uid, replacement.st_gid) != (original.st_uid, original.st_gid):
                try:
                    os.fchown(f.fileno(), original.st_uid, original.st_gid)
                except OSError as error:
                    raise OSError('cannot preserve enablement owner/group: {}'.format(error)) from error
            # The temporary file remains private with an inherited default ACL.
            # Remove or copy that ACL before restoring the original mode:
            # chmod first could enable inherited named-user permissions.
            copy_xattrs(target, tmp_path, acl_only=True)
            os.fchmod(f.fileno(), stat.S_IMODE(original.st_mode))
            # User xattrs can require file write permission, so copy them only
            # after restoring the original access restrictions and ownership.
            skipped = copy_xattrs(target, tmp_path, acl_only=False)
            os.fsync(f.fileno())
        directory_fd = os.open(os.path.dirname(target), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.replace(tmp_path, target)
            tmp_path = None
            print(f"updated {path}", flush=True)
            for attr, error in skipped:
                print('[{}] WARNING: Could not reconcile extended attribute {}: {}'.format(
                    sys.argv[4], attr, error), file=sys.stderr)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


directory = Path(sys.argv[1])
try:
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        sys.exit("Expected a regular extension directory")
    files = list(directory.iterdir()) if directory.exists() else []
    for path in files:
        if path.name not in {"qwen-extension.json", ".qwen-extension-install.json"}:
            sys.exit(f"Preserving additional extension data at {path}")
        if path.is_symlink() or not path.is_file():
            sys.exit(f"Unexpected registration file at {path}")
        record = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys
        )
        if isinstance(record, dict) and record.get("type") == "link":
            sys.exit(f"Qwen CLI required for linked extension at {path}")
        if not isinstance(record, dict) or record.get("name") != sys.argv[2]:
            sys.exit(f"Cannot verify extension identity in {path}")

    clean_enablement(Path(sys.argv[3]), sys.argv[2])
    for path in files:
        path.unlink()
    if directory.exists():
        directory.rmdir()
        print(f"removed {directory}", flush=True)
except (OSError, ValueError) as error:
    sys.exit(str(error))
PY
}

if [ -e "$EXTENSION_DIR" ] || [ -L "$EXTENSION_DIR" ] ||
    [ -e "$ENABLEMENT_FILE" ] || [ -L "$ENABLEMENT_FILE" ]; then
    if ! remove_legacy_registration; then
        echo "[${COMPONENT}] ERROR: could not clean up $EXTENSION_DIR or $ENABLEMENT_FILE safely." >&2
        echo "[${COMPONENT}] ${AGENT} plugin removal is incomplete; restore the qwen CLI and re-run this script." >&2
        exit 1
    fi
fi

echo "[${COMPONENT}] manual cleanup complete."
