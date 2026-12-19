#!/usr/bin/env bash
# install.sh — Register tokenless plugin for Qwen Code via `qwen extensions link`.
#
# Responsibility boundary:
#   - This script ONLY deploys an already-stamped plugin manifest.
#   - Manifest stamping (qwen-extension.json.in -> qwen-extension.json) is the
#     Makefile's job:
#       make -C src/tokenless stamp-adapter-templates
#     which `make install` runs automatically before `install-adapter-resources`
#     copies the result into $SHARE_DIR/qwencode.
#   - A dev-only fallback stamps the manifest in place when called outside the
#     RPM/Makefile flow, so adapter-install works on a freshly checked-out tree.
#
# Qwen Code extensions can be installed via `link` (local path, no npm build
# needed) or `install` (local path, copies files). We use `link` so that
# changes to the adapter directory are reflected immediately without reinstall.
set -euo pipefail

AGENT="${ANOLISA_TARGET:-qwencode}"
COMPONENT="${ANOLISA_COMPONENT:-tokenless}"
ADAPTER_DIR="${ANOLISA_ADAPTER_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"

PLUGIN_SRC="$ADAPTER_DIR/qwencode"
EXTENSION_NAME="tokenless"

QWEN_BIN="${QWEN_BIN:-}"
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
if [ -z "$QWEN_BIN" ]; then
    QWEN_BIN="$(command -v qwen 2>/dev/null || true)"
fi

DRY_RUN="${ANOLISA_DRY_RUN:-0}"

echo "[${COMPONENT}] Installing ${AGENT} plugin..."

if ! command -v "$QWEN_BIN" &>/dev/null; then
    echo "[${COMPONENT}] qwen CLI not found (QWEN_BIN=${QWEN_BIN}) — skipping plugin installation."
    echo "[${COMPONENT}] Install Qwen Code first, then run this script again."
    exit 0
fi

if [ ! -d "$PLUGIN_SRC" ]; then
    echo "[${COMPONENT}] Plugin source not found: $PLUGIN_SRC" >&2
    exit 1
fi

# Dev-only fallback: stamp qwen-extension.json from .in template when Makefile
# hasn't run yet. Production installs (RPM, `make install`) ship a stamped
# manifest inside SHARE_DIR, so this branch is a no-op in those flows.
EXTENSION_MANIFEST="$PLUGIN_SRC/qwen-extension.json"
EXTENSION_TEMPLATE="$PLUGIN_SRC/qwen-extension.json.in"
if [ ! -f "$EXTENSION_MANIFEST" ] && [ ! -f "$EXTENSION_TEMPLATE" ]; then
    echo "[${COMPONENT}] ERROR: $EXTENSION_MANIFEST missing." >&2
    echo "[${COMPONENT}]        Stamp the manifest first:" >&2
    echo "[${COMPONENT}]            make -C src/tokenless stamp-adapter-templates" >&2
    exit 1
fi

# Preview before any write or CLI invocation: re-linking first uninstalls
# the active extension, which a dry-run must leave in place.
if [ "$DRY_RUN" = "1" ]; then
    if [ ! -f "$EXTENSION_MANIFEST" ]; then
        echo "DRY-RUN: stamp $EXTENSION_MANIFEST from $EXTENSION_TEMPLATE"
    fi
    echo "DRY-RUN: $QWEN_BIN extensions link $PLUGIN_SRC"
    exit 0
fi

if [ ! -f "$EXTENSION_MANIFEST" ]; then
    VERSION="${TOKENLESS_VERSION:-${ANOLISA_VERSION:-0.0.0-dev}}"
    sed "s/@VERSION@/${VERSION}/g" "$EXTENSION_TEMPLATE" > "$EXTENSION_MANIFEST"
    echo "[${COMPONENT}] dev-fallback: stamped qwen-extension.json (version=${VERSION}) — production builds should stamp via Makefile"
fi

# Idempotent: unlink first if already linked, then link again.
# `qwen extensions list` may not reliably show link state, so we
# always re-link to ensure the latest version is active.
# grep -q can give Qwen SIGPIPE on a long list, so pipefail reports a false miss.
if "$QWEN_BIN" extensions list 2>/dev/null | grep -cE "(^|[[:space:]])${EXTENSION_NAME}([[:space:]]|$)" >/dev/null; then
    echo "[${COMPONENT}] extension '${EXTENSION_NAME}' already registered, re-linking..."
    if ! "$QWEN_BIN" extensions uninstall "$EXTENSION_NAME" 2>/dev/null; then
        echo "[${COMPONENT}] WARNING: qwen extensions uninstall failed (non-fatal, will re-link)"
    fi
fi

echo "[${COMPONENT}] linking extension from ${PLUGIN_SRC}..."
"$QWEN_BIN" extensions link "$PLUGIN_SRC" \
    || { echo "[${COMPONENT}] ERROR: qwen extensions link failed" >&2; exit 1; }

# Verify the extension was registered.
# grep -q can give Qwen SIGPIPE on a long list, so pipefail reports a false miss.
if "$QWEN_BIN" extensions list 2>/dev/null | grep -cE "(^|[[:space:]])${EXTENSION_NAME}([[:space:]]|$)" >/dev/null; then
    echo "[${COMPONENT}] ${AGENT} plugin installed and linked via qwen CLI."
else
    echo "[${COMPONENT}] WARNING: extension '${EXTENSION_NAME}' may not be visible in extensions list yet."
    echo "[${COMPONENT}] Run 'qwen extensions list' or restart qwen-code to confirm."
fi

# Clean up tokenless-specific hook entries from settings.json — the
# extension's qwen-extension.json already provides all hooks, so duplicate
# entries in settings.json cause double registration (2x invocations per
# event). Only remove hook entries whose name starts with "tokenless-",
# preserving any user-defined hooks that may also exist.
# Qwen Code stores global settings under ~/.qwen/settings.json.
SETTINGS_JSON="$HOME/.qwen/settings.json"
if [ -f "$SETTINGS_JSON" ] && command -v python3 &>/dev/null; then
    if python3 -c "
import errno, json, os, stat, sys, tempfile
path = sys.argv[1]
component = sys.argv[2]
replaced = False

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

def write_settings(d):
    global replaced
    # Replace the real target so a symlinked settings.json stays a symlink.
    # Write and sync the replacement before changing the directory entry.
    target = os.path.realpath(path)
    # Check the effective write permission without truncating the settings.
    # Replacing a directory entry alone would bypass a read-only file.
    original_fd = os.open(target, os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        original = os.fstat(original_fd)
        require_no_macos_acl(original_fd)
    finally:
        os.close(original_fd)
    if original.st_nlink != 1:
        # Replacing one hard link would leave the others pointing at stale data.
        raise OSError('settings file has multiple hard links; resolve them before retrying')
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix='.settings.json.', dir=os.path.dirname(target))
        with os.fdopen(fd, 'w') as f:
            # Keep the new contents private even if the original owner lacks
            # access and ownership must be transferred before copying the ACL.
            os.fchmod(f.fileno(), 0)
            # A macOS directory can grant access through an inherited ACL even
            # when the temporary file's mode is zero. Check before any data is
            # written, and leave the original intact if that ACL exists.
            require_no_macos_acl(f.fileno())
            json.dump(d, f, indent=2)
            f.flush()
            replacement = os.fstat(f.fileno())
            if (replacement.st_uid, replacement.st_gid) != (original.st_uid, original.st_gid):
                try:
                    os.fchown(f.fileno(), original.st_uid, original.st_gid)
                except OSError as error:
                    raise OSError('cannot preserve settings owner/group: {}'.format(error)) from error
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
            replaced = True
            tmp_path = None
            for attr, error in skipped:
                print('[{}] WARNING: Could not reconcile extended attribute {}: {}'.format(
                    component, attr, error), file=sys.stderr)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
try:
    with open(path) as f:
        d = json.load(f)
except Exception as error:
    print('[{}] Cleanup detail: {}'.format(component, error), file=sys.stderr)
    sys.exit(1)
if not isinstance(d, dict) or not isinstance(d.get('hooks'), dict):
    sys.exit(3)
changed = False
for event, definitions in d['hooks'].items():
    if not isinstance(definitions, list):
        continue
    filtered = []
    for defn in definitions:
        if not isinstance(defn, dict):
            filtered.append(defn)
            continue
        hooks = defn.get('hooks', [])
        if not isinstance(hooks, list):
            filtered.append(defn)
            continue
        remaining = [h for h in hooks
                     if not (isinstance(h, dict)
                             and isinstance(h.get('name'), str)
                             and h['name'].startswith('tokenless-'))]
        if len(remaining) != len(hooks):
            changed = True
            if not remaining:
                continue
            defn = {**defn, 'hooks': remaining}
        filtered.append(defn)
    d['hooks'][event] = filtered
# If all hook events are now empty, remove the entire hooks key.
if all(isinstance(v, list) and not v for v in d['hooks'].values()):
    del d['hooks']
if changed:
    try:
        write_settings(d)
    except Exception as error:
        print('[{}] Cleanup detail: {}'.format(component, error), file=sys.stderr)
        sys.exit(4 if replaced else 1)
    sys.exit(0)
sys.exit(3)
" "$SETTINGS_JSON" "$COMPONENT"; then
        echo "[${COMPONENT}] Cleaned up tokenless hook entries from ${SETTINGS_JSON} (extension provides them via qwen-extension.json)."
    else
        cleanup_status=$?
        if [ "$cleanup_status" -eq 4 ]; then
            echo "[${COMPONENT}] WARNING: Settings in ${SETTINGS_JSON} were replaced, but final synchronization failed; the change may not survive a crash." >&2
        elif [ "$cleanup_status" -ne 3 ]; then
            echo "[${COMPONENT}] WARNING: Could not clean up legacy hooks in ${SETTINGS_JSON}; the existing settings were left unchanged." >&2
        fi
    fi
fi
