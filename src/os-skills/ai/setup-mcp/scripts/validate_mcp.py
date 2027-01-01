#!/usr/bin/env python3
"""
validate_mcp.py - Merge and check MCP server config for cosh.

Usage:
  python3 validate_mcp.py '<json>' --merge PATH   # Merge into config file
  python3 validate_mcp.py --check PATH             # Check existing config
"""

import errno
import io
import ipaddress
import json
import math
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlsplit

FORBIDDEN_FIELDS = {"type", "transport", "disabled", "alwaysAllow", "scope"}


class _JSONNumberError(ValueError):
    """A number cannot be written back as JSON without changing its value."""


def _reject_nonfinite(_token: str) -> None:
    raise _JSONNumberError("non-finite JSON number")


def _checked_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        _reject_nonfinite(token)
    # Compare decimal values as written. Binary 0.1 is inexact, but the JSON
    # writer emits 0.1 again, so it and equivalent spellings are safe.
    try:
        original = Decimal(token)
    except InvalidOperation:
        raise _JSONNumberError("JSON number is out of range") from None
    if original != Decimal(json.dumps(value)):
        raise _JSONNumberError("JSON number would lose precision")
    return value


class _DuplicateKeyError(ValueError):
    """Keep ambiguous settings out of the malformed-file recovery path."""


def _unique_object(pairs: list) -> dict:
    # The default decoder silently drops every occurrence except the last.
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateKeyError(f"duplicate JSON key {key!a}")
        obj[key] = value
    return obj


def _checked_int(token: str) -> int:
    # Python 3.11+ (and backported 3.8-3.10) rejects integer tokens exceeding
    # sys.get_int_max_str_digits() with a bare ValueError instead of JSONDecodeError.
    try:
        return int(token)
    except ValueError:
        raise _JSONNumberError("JSON integer is out of range") from None


_JSON_DECODE_OPTIONS = {
    "object_pairs_hook": _unique_object,
    "parse_constant": _reject_nonfinite,
    "parse_float": _checked_float,
    "parse_int": _checked_int,
}


class _SurrogateError(ValueError):
    """Decoded JSON contains a string that cannot be saved as UTF-8."""


def _validate_unicode(document):
    # JSON escapes can decode to lone surrogates even in an ASCII file.
    # Walk iteratively so valid deep arrays do not consume Python frames.
    pending = [document]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                raise _SurrogateError("unpaired Unicode surrogate") from None


def _publish_new_backup(staging, path):
    """Return the staging name still needing cleanup, if any."""
    if os.name == "nt":
        os.rename(staging, path)
        return None
    os.link(staging, path)
    return staging


def _matches_backup(path, original, published):
    """Use the original config as the reference until its final rename."""
    try:
        if not stat.S_ISREG(published.st_mode) or not os.path.samestat(os.lstat(path), published):
            return False
        if not stat.S_ISREG(os.stat(original).st_mode):
            return False
        with open(path, "rb") as backup, open(original, "rb") as source:
            for block in iter(lambda: source.read(64 * 1024), b""):
                if backup.read(len(block)) != block:
                    return False
            return not backup.read(1) and os.path.samestat(os.lstat(path), published)
    except OSError:
        return False


def _backup_privately(src_path, dst_path, previous_symlink):
    """Stage a private copy, without replacing a newly occupied backup slot."""
    dst_dir = os.path.dirname(os.path.abspath(dst_path)) or "."
    os.makedirs(dst_dir, exist_ok=True)
    staging = None
    fd = None
    try:
        with open(src_path, "rb") as src:
            fd, staging = tempfile.mkstemp(
                dir=dst_dir,
                prefix=".",
                suffix=".tmp",
            )
            with os.fdopen(fd, "wb") as dst:
                fd = None
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
                staged = os.fstat(dst.fileno())
        if previous_symlink is None:
            staging = _publish_new_backup(staging, dst_path)
        else:
            if os.readlink(dst_path) != previous_symlink:
                raise OSError("backup symlink changed during copy")
            os.replace(staging, dst_path)
            staging = None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if staging and os.path.exists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass
    # A Windows rename can change the file ID on exFAT.
    return os.lstat(dst_path) if os.name == "nt" else staged


def _inspect_backup_slot(config_path: str, backup_path: str) -> tuple:
    """Abort if a non-symlink backup exists; return (absent, symlink_target)."""
    # Regular .bak files hold earlier recovery copies and must not be replaced;
    # symlinks are replaced atomically without following their target.
    try:
        st = os.lstat(backup_path)
    except FileNotFoundError:
        return True, None
    except OSError as err:
        print(f"ERROR: Cannot back up {config_path}: {err}", file=sys.stderr)
        sys.exit(1)
    if not stat.S_ISLNK(st.st_mode):
        print(f"ERROR: Cannot back up {config_path}: backup already exists at {backup_path}; refusing to overwrite it", file=sys.stderr)
        sys.exit(1)
    try:
        return False, os.readlink(backup_path)
    except FileNotFoundError:
        return True, None
    except OSError as err:
        print(f"ERROR: Cannot back up {config_path}: {err}", file=sys.stderr)
        sys.exit(1)


def _ensure_backup_writable(config_path: str, backup_path: str) -> bool:
    """Abort if a regular recovery backup exists; return True when absent."""
    absent, _ = _inspect_backup_slot(config_path, backup_path)
    return absent


def _restore_backup_symlink(backup_path: str, link_target: str, published) -> None:
    """Best-effort restore of a pre-existing .bak symlink after a failed publish."""
    dst_dir = os.path.dirname(os.path.abspath(backup_path)) or "."
    try:
        with tempfile.TemporaryDirectory(
            dir=dst_dir, prefix="."
        ) as tmp_dir:
            staged_link = os.path.join(tmp_dir, "link")
            os.symlink(link_target, staged_link)
            if os.path.samestat(os.lstat(backup_path), published):
                os.replace(staged_link, backup_path)
            return
    except OSError:
        pass
    saved_backup = None
    moved_backup = False
    try:
        fd, saved_backup = tempfile.mkstemp(
            dir=dst_dir, prefix=".", suffix=".bak"
        )
        os.close(fd)
        if not os.path.samestat(os.lstat(backup_path), published):
            os.remove(saved_backup)
            return
        os.replace(backup_path, saved_backup)
        moved_backup = True
        os.symlink(link_target, backup_path)
    except OSError:
        if moved_backup:
            try:
                saved_backup = _publish_new_backup(saved_backup, backup_path)
            except FileExistsError:
                pass  # Leave the other writer's file in place.
            except OSError:
                return
    if saved_backup is not None:
        try:
            os.remove(saved_backup)
        except OSError:
            pass


def _merge_target(config_path: str) -> str:
    # Follow an existing dotfile link, but replace a dangling link itself.
    if os.path.islink(config_path) and not os.path.exists(config_path):
        parent = os.path.realpath(os.path.dirname(config_path) or ".")
        return os.path.join(parent, os.path.basename(config_path))
    return os.path.realpath(config_path)


def _check_merge_target(config_path: str, target: str) -> None:
    # The merge lock does not prevent a profile switch through a symlink.
    if _merge_target(config_path) != target:
        raise OSError("config target changed during merge, check the active profile and retry")


def _try_merge_lock(target: str) -> int:
    # Replacing the settings changes its inode. Keep the lock on an object
    # that survives publication, even when the destination is initially absent.
    parent = os.path.dirname(target)
    if os.name == "nt":
        # Delete on close also releases the reservation on process exit.
        guard = os.path.join(parent, f".{os.path.basename(target)}.merge.lock")
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY
        return os.open(guard, flags, 0o600)

    import fcntl

    # A directory lock leaves no stale file after a crash. Merges in the
    # same directory share this short critical section on POSIX.
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _has_ascii_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value)


def _has_path_control_chars(value: str) -> bool:
    if _has_ascii_control_chars(value):
        return True
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in value):
        return False
    try:
        raw = value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return True
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return any(0x80 <= byte <= 0x9F for byte in raw)
    return _has_ascii_control_chars(decoded)


def _validate_config_path(config_path: str) -> None:
    """Reject empty, whitespace-only, or NUL-containing config paths."""
    if not isinstance(config_path, str) or not config_path.strip():
        print("ERROR: Config path is required", file=sys.stderr)
        sys.exit(1)
    if "\x00" in config_path:
        print("ERROR: Config path must not contain NUL bytes", file=sys.stderr)
        sys.exit(1)
    if _has_path_control_chars(config_path):
        print("ERROR: Config path must not contain control characters", file=sys.stderr)
        sys.exit(1)


def _valid_home(value: str) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not _has_path_control_chars(value)
        and os.path.isabs(value)
    )


def _has_available_home(raw: str) -> bool:
    """Return True when the home directory named by a leading '~' is usable."""
    is_current = raw == "~" or raw[1:2] in (("/", "\\") if os.name == "nt" else ("/",))
    if os.name == "nt":
        if not is_current:
            return False
        if "USERPROFILE" in os.environ:
            return _valid_home(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            drive = os.environ.get("HOMEDRIVE", "")
            if _has_path_control_chars(drive):
                return False
            return _valid_home(os.path.join(drive, os.environ["HOMEPATH"]))
        return _valid_home(os.environ.get("HOME", ""))
    if is_current and "HOME" in os.environ:
        return _valid_home(os.environ["HOME"])
    try:
        import pwd
    except ImportError:
        return False
    try:
        if is_current:
            getuid, getpwuid = getattr(os, "getuid", None), getattr(pwd, "getpwuid", None)
            return callable(getuid) and callable(getpwuid) and _valid_home(getpwuid(getuid()).pw_dir)
        username = raw[1:].partition("/")[0]
        getpwnam = getattr(pwd, "getpwnam", None)
        return callable(getpwnam) and _valid_home(getpwnam(username).pw_dir)
    except (KeyError, AttributeError, OSError, UnicodeError):
        return False


def _expand_home_path(config_path: str) -> str:
    """Expand a literal leading '~' only against a usable home directory."""
    if not config_path.startswith("~"):
        return config_path
    is_current = config_path == "~" or config_path[1:2] in (("/", "\\") if os.name == "nt" else ("/",))
    if not is_current and (os.name == "nt" or config_path.startswith("~\\")):
        return config_path
    unavailable = (
        "ERROR: cannot expand home directory in config path: "
        f"home directory is unavailable or blank: {config_path}"
    )
    if not _has_available_home(config_path):
        print(unavailable, file=sys.stderr)
        sys.exit(1)
    try:
        expanded = os.path.expanduser(config_path)
    except (RuntimeError, OSError):
        expanded = ""
    if expanded.startswith("~") and os.name == "nt" and is_current:
        home = os.environ.get("HOME", "")
        if _valid_home(home):
            suffix = config_path[2:].lstrip("/\\") if len(config_path) > 1 else ""
            expanded = os.path.join(home, suffix) if suffix else home
    if (
        not expanded
        or expanded.startswith("~")
        or not os.path.isabs(expanded)
        or _has_path_control_chars(expanded)
    ):
        print(unavailable, file=sys.stderr)
        sys.exit(1)
    return expanded


def _reject_trailing_separator(config_path: str) -> None:
    """Reject directory-style paths before realpath() strips trailing separators."""
    separators = (os.sep, os.altsep) if os.altsep else (os.sep,)
    if config_path.endswith(separators):
        print(
            f"ERROR: Config path must be a file path, not a directory: {config_path}",
            file=sys.stderr,
        )
        sys.exit(1)


def _reject_unfollowable_dots(config_path: str) -> None:
    """Reject "." and ".." that realpath() would collapse but open() cannot follow.

    merge() writes to the realpath() of the config path but reads the path as
    given. For "missing/../settings.json", "file/../settings.json" or
    "settings.json/." the read finds nothing while the write lands on an
    existing file, which would be replaced without its settings.
    """
    separators = os.sep + (os.altsep or "")
    parts = re.split(f"[{re.escape(separators)}]", config_path)
    if parts[-1] in (".", ".."):
        print(
            f"ERROR: Config path must be a file path, not a directory: {config_path}",
            file=sys.stderr,
        )
        sys.exit(1)
    for index, part in enumerate(parts):
        if part not in (".", "..") or index == 0:
            continue
        # Like open(), "." and ".." need the path before them to be a directory
        # this process can actually search. os.path.isdir() is stat()-based and
        # stays True for a mode-000 directory, where open() then fails with
        # EACCES; probing the directory entry itself catches that case.
        prefix = os.sep.join(parts[:index]) or os.sep
        try:
            os.stat(os.path.join(prefix, os.curdir))
        except OSError:
            print(
                "ERROR: Config path goes through a missing directory or a file: "
                f"{config_path}",
                file=sys.stderr,
            )
            sys.exit(1)


def merge(json_str, config_path):
    """Parse input JSON, merge mcpServers into existing config, write back.

    An existing config this script cannot read is not treated as an empty one:
    the merge rewrites the whole file, so falling back would delete whatever
    the file held that is not `mcpServers`.
    """
    _validate_config_path(config_path)
    _reject_trailing_separator(config_path)
    _reject_unfollowable_dots(config_path)

    try:
        if json_str.startswith("\ufeff"):
            json_str = json_str[1:]
        new = json.loads(json_str, **_JSON_DECODE_OPTIONS)
        _validate_unicode(new)
    except (
        json.JSONDecodeError,
        _DuplicateKeyError,
        _JSONNumberError,
        _SurrogateError,
        RecursionError,
    ) as e:
        print(f"ERROR: Invalid JSON: {e}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(new, dict):
        print("ERROR: Input JSON is not an object", file=sys.stderr)
        sys.exit(1)

    servers = new.get("mcpServers", {})
    if not isinstance(servers, dict):
        print("ERROR: mcpServers must be a JSON object", file=sys.stderr)
        sys.exit(1)
    if not servers:
        print("ERROR: No mcpServers found in input", file=sys.stderr)
        sys.exit(1)
    # Reject the entire update before touching the settings or their backup.
    ok = _check_servers(servers, warn_unsupported=False)
    if "mcp" in new and not _check_mcp_settings(new["mcp"]):
        ok = False
    if not ok:
        sys.exit(1)

    target = _merge_target(config_path)
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        deadline = time.monotonic() + 2
        while True:
            try:
                lock = _try_merge_lock(target)
                break
            except (BlockingIOError, FileExistsError):
                if time.monotonic() >= deadline:
                    print(f"ERROR: Config busy: {config_path}", file=sys.stderr)
                    sys.exit(1)
                time.sleep(0.025)
    except OSError as e:
        print(f"ERROR: Cannot write {config_path}: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        merged = _merge_locked(new, config_path, target)
    finally:
        os.close(lock)

    try:
        print(json.dumps(merged, indent=2, ensure_ascii=False))
    except RecursionError as e:
        print(f"ERROR: Cannot serialize {config_path}: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"\nWritten to: {config_path}", file=sys.stderr)


def _merge_locked(new: dict, config_path: str, target: str) -> dict:
    """Read the current settings only after the preceding writer has finished."""
    existing = {}
    needs_backup = False
    try:
        _check_merge_target(config_path, target)
        config_stat = os.stat(config_path)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            config_exists = False
        else:
            # exists() reports False for EACCES as well, which would make the
            # merge treat an unreadable config as empty and replace it.
            print(f"ERROR: Cannot read {config_path}: {e}", file=sys.stderr)
            sys.exit(1)
    else:
        if not stat.S_ISREG(config_stat.st_mode):
            # open() blocks forever on a FIFO and raises on a directory.
            print(
                f"ERROR: Cannot read {config_path}: not a regular file",
                file=sys.stderr,
            )
            sys.exit(1)
        config_exists = True
    if config_exists:
        try:
            with open(config_path, "r", encoding="utf-8-sig") as f:
                existing = json.load(f, **_JSON_DECODE_OPTIONS)
            _validate_unicode(existing)
        except (
            _DuplicateKeyError,
            _JSONNumberError,
            _SurrogateError,
            RecursionError,
        ) as e:
            print(
                f"ERROR: {e} in {config_path}; refusing to overwrite it",
                file=sys.stderr,
            )
            sys.exit(1)
        except UnicodeDecodeError as e:
            # This merge rewrites the file, so an undecodable one is fatal:
            # the settings it holds may be ones this script cannot represent,
            # and rewriting would drop them with no trace. Fail closed and
            # leave the file byte-identical.
            print(f"ERROR: Cannot decode {config_path} as UTF-8: {e}", file=sys.stderr)
            sys.exit(1)
        except json.JSONDecodeError as e:
            print(f"WARNING: Could not parse {config_path}: {e}", file=sys.stderr)
            needs_backup = True
        except OSError as e:
            print(f"ERROR: Cannot read {config_path}: {e}", file=sys.stderr)
            sys.exit(1)

    if not isinstance(existing, dict):
        print(f"ERROR: Config in {config_path} is not a JSON object; refusing to overwrite it",
              file=sys.stderr)
        sys.exit(1)

    # Merge. A non-object mcpServers in the existing config follows the same
    # lenient policy as an unparseable config file: warn and start fresh.
    if not isinstance(existing.get("mcpServers"), dict):
        if "mcpServers" in existing:
            needs_backup = True
            print(f"WARNING: mcpServers in {config_path} is not an object; resetting it",
                  file=sys.stderr)
        existing["mcpServers"] = {}
    existing["mcpServers"].update(new["mcpServers"])

    if "mcp" in new and isinstance(new["mcp"], dict):
        if not isinstance(existing.get("mcp"), dict):
            if "mcp" in existing:
                # The validator treats a null mcp as unset.
                if existing["mcp"] is not None:
                    needs_backup = True
                print(
                    f"WARNING: mcp in {config_path} is not an object; resetting it",
                    file=sys.stderr,
                )
            existing["mcp"] = {}
        existing["mcp"].update(new["mcp"])

    # The merged mcp object is what the next reader sees, so validate it even
    # when the update did not carry an mcp key of its own.
    if "mcp" in existing and not _check_mcp_settings(existing["mcp"]):
        print(
            f"ERROR: mcp in {config_path} is invalid; refusing to overwrite it",
            file=sys.stderr,
        )
        sys.exit(1)

    # A section reset can discard data even when the rest of the JSON parsed.
    # Both resets share the same private backup. Check its path now and
    # publish the original bytes only after the new settings have synced.
    backup_path = f"{config_path}.bak" if needs_backup else None
    if backup_path is not None:
        _ensure_backup_writable(config_path, backup_path)

    # Pre-serialize before staging or replacing so a RecursionError on a
    # parsable-but-deep structure fails cleanly with no .tmp or .bak left behind.
    try:
        json.dumps(existing, indent=2, ensure_ascii=False)
    except RecursionError as e:
        print(f"ERROR: Cannot serialize {config_path}: {e}", file=sys.stderr)
        sys.exit(1)

    # Write. `open(config_path, "w")` truncates before it writes, so a failure
    # part-way would leave a half-written settings file in place of the
    # original; stage beside it and rename instead.
    # The rename publishes a new inode, so it also publishes that inode's
    # mode: a fresh staging file must start private (`0600`) from creation via
    # `mkstemp` before any headers or `env` secrets are written, avoiding both
    # a pre-chmod world-readable window and a predictable `<target>.tmp` path.
    target_dir = os.path.dirname(target) or "."
    try:
        keep_mode = stat.S_IMODE(os.stat(target).st_mode)
    except OSError:
        keep_mode = 0o600
    staging = None
    fd = None
    try:
        fd, staging = tempfile.mkstemp(
            dir=target_dir,
            prefix=".",
            suffix=".tmp",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None
            json.dump(existing, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            if keep_mode != 0o600 and hasattr(os, "fchmod"):
                os.fchmod(f.fileno(), keep_mode)
            os.fsync(f.fileno())
        if keep_mode != 0o600 and not hasattr(os, "fchmod"):
            os.chmod(staging, keep_mode)
        published = None
        previous_backup_symlink = None
        if backup_path is not None:
            _check_merge_target(config_path, target)
            _, previous_backup_symlink = _inspect_backup_slot(config_path, backup_path)
            try:
                published = _backup_privately(config_path, backup_path, previous_backup_symlink)
            except OSError as backup_error:
                print(f"ERROR: Cannot back up {config_path}: {backup_error}", file=sys.stderr)
                sys.exit(1)
        try:
            # Replacing a .bak symlink can redirect the config path itself.
            # Use the same rollback as a failed rename before changing the target.
            if previous_backup_symlink is not None and not os.path.samefile(config_path, target):
                raise OSError("replacing the backup changed the config path")
            if published is not None and not _matches_backup(backup_path, target, published):
                raise OSError("backup changed or differs from the original config")
            _check_merge_target(config_path, target)
            os.replace(staging, target)
            staging = None
        except OSError:
            if published is not None and _matches_backup(backup_path, target, published):
                if previous_backup_symlink is not None:
                    _restore_backup_symlink(backup_path, previous_backup_symlink, published)
                else:
                    try:
                        os.remove(backup_path)
                    except OSError:
                        pass
            raise
        if backup_path is not None:
            print(f"WARNING: Original kept at {backup_path}", file=sys.stderr)
    except RecursionError as e:
        print(f"ERROR: Cannot serialize {config_path}: {e}", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        print(f"ERROR: Cannot write {config_path}: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if staging and os.path.exists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass

    return existing


def check(config_path):
    """Validate an existing config file."""
    _validate_config_path(config_path)
    _reject_trailing_separator(config_path)
    _reject_unfollowable_dots(config_path)
    try:
        config_stat = os.stat(config_path)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            print(f"ERROR: File not found: {config_path}", file=sys.stderr)
        else:
            print(f"ERROR: Cannot read {config_path}: {e}", file=sys.stderr)
        sys.exit(1)
    if not stat.S_ISREG(config_stat.st_mode):
        print(
            f"ERROR: Cannot read {config_path}: not a regular file",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        with open(config_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f, **_JSON_DECODE_OPTIONS)
        _validate_unicode(data)
    except UnicodeDecodeError as e:
        print(f"ERROR: Cannot decode {config_path} as UTF-8: {e}", file=sys.stderr)
        sys.exit(1)
    except (
        json.JSONDecodeError,
        _DuplicateKeyError,
        _JSONNumberError,
        _SurrogateError,
        RecursionError,
    ) as e:
        print(f"ERROR: Invalid JSON: {e}", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        print(f"ERROR: Cannot read {config_path}: {e}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(data, dict):
        print("ERROR: Config is not a JSON object", file=sys.stderr)
        sys.exit(1)

    servers = data.get("mcpServers", {})
    if not isinstance(servers, dict):
        print(f"ERROR: mcpServers in {config_path} is not a JSON object", file=sys.stderr)
        sys.exit(1)
    ok = True
    if "mcp" in data and not _check_mcp_settings(data["mcp"]):
        ok = False
    if not servers:
        if ok:
            print(f"No mcpServers in {config_path}")
        sys.exit(0 if ok else 1)

    if not _check_servers(servers, warn_unsupported=True):
        ok = False
    if ok:
        print(f"OK: {len(servers)} server(s) in {config_path}")
    sys.exit(0 if ok else 1)


def _check_header_syntax(name: str, headers: dict) -> bool:
    """Check remote header names and values as Copilot Shell's fetch() does.

    Report entries by position. A pasted "Authorization: Bearer ..." line can
    put the secret in the name, so neither side of an entry is printed.
    """
    ok = True
    for index, (key, value) in enumerate(headers.items(), 1):
        # Names are sent as written: $VAR is expanded only in values.
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
            print(
                f"ERROR: [{name}] headers entry {index} has an invalid name; "
                "use only letters, digits and !#$%&'*+-.^_`|~ "
                "(no spaces or colon)",
                file=sys.stderr,
            )
            ok = False
        # The shared env/headers check reports these by position.
        if not isinstance(value, str) or "\x00" in value:
            continue
        # A variable's name is not sent. Leave a stand-in, so that a line
        # break next to the variable still counts as inside the value.
        literal = re.sub(
            r"\$(?:[0-9A-Za-z_]+|\{[^}\x00-\x1f\x7f]+\})", "x", value
        )
        # fetch() trims these at both ends. It accepts tabs and Latin-1 inside.
        if re.search(
            r"[\x01-\x08\x0a-\x1f\x7f]|[^\x00-\xff]", literal.strip("\t\n\r ")
        ):
            print(
                f"ERROR: [{name}] headers entry {index} has an invalid value; "
                "remove line breaks, control characters and characters "
                "outside Latin-1",
                file=sys.stderr,
            )
            ok = False
    return ok


_RUNTIME_VARIABLE = r"\$(?:[0-9A-Za-z_]+|\{[^}]+\})"
_FORBIDDEN_DOMAIN_CHAR = re.compile(r"[\x00-\x20\x7f#%/:<>?@\[\\\]^|]")
_BRACKETED_HOSTPORT = re.compile(r"\[([^\[\]%]+)\](?::([0-9]*))?")
_IDNA_STRIPPED_FORMAT_CHARS = frozenset(
    "\u00ad\u200b\u2060\u2064\ufeff\U0001bca0\U0001bca1\U0001bca2\U0001bca3"
)
_IDNA_IGNORED_FORMAT_CHARS = _IDNA_STRIPPED_FORMAT_CHARS | frozenset("\u200c\u200d")
_IDNA_DISALLOWED_CATEGORIES = frozenset(("Cc", "Cf", "Co", "Cs", "Zl", "Zp", "Zs"))
_IDNA_MAPPED_DOT_CHARS = frozenset("\u2024\u2025\u2026\ufe12\ufe19\ufe30\ufe52")


def _strip_idna_ignored(host: str) -> str:
    """Remove format characters that UTS #46 IDNA mapping unconditionally ignores."""
    return "".join(char for char in host if char not in _IDNA_STRIPPED_FORMAT_CHARS)


def _valid_punycode_label(label: str) -> bool:
    """Return True when an ``xn--`` label decodes to a canonical UTS #46 U-label."""
    body = label[4:]
    if not body or not _is_ascii(body):
        return False
    try:
        decoded = body.encode("ascii").decode("punycode")
    except (UnicodeError, ValueError):
        return False
    if not decoded or _is_ascii(decoded):
        return False
    if decoded != decoded.lower():
        return False
    if unicodedata.normalize("NFKC", decoded) != decoded:
        return False
    if (
        "." in decoded
        or "\u3002" in decoded
        or _FORBIDDEN_DOMAIN_CHAR.search(decoded)
        or any(char.isspace() for char in decoded)
        or any(char in _IDNA_STRIPPED_FORMAT_CHARS for char in decoded)
        or _has_idna_disallowed_host_char(decoded)
    ):
        return False
    try:
        reencoded = decoded.encode("punycode").decode("ascii")
    except (UnicodeError, ValueError):
        return False
    return reencoded == body


def _has_idna_disallowed_host_char(host: str) -> bool:
    """Reject host characters that WHATWG IDNA processing refuses to map.

    The ignored format characters are dropped by IDNA mapping, and ZWNJ/ZWJ
    are context-dependent (UTS46 CheckContextJ), so both are left to the
    runtime. Other format controls, C1 controls, private-use and separator
    characters, and the compatibility dot characters UTS46 maps to "." are
    rejected; Node's URL parser rejects these classes as well.
    """
    for char in host:
        if char in _IDNA_IGNORED_FORMAT_CHARS:
            continue
        if char in _IDNA_MAPPED_DOT_CHARS:
            return True
        if unicodedata.category(char) in _IDNA_DISALLOWED_CATEGORIES:
            return True
    return False


def _valid_remote_host(parts) -> bool:
    """Reject host values that WHATWG URL parsers refuse to load."""
    hostport = parts.netloc.rsplit("@", 1)[-1]
    if hostport.startswith("["):
        # Parse bracketed IPv6 directly from hostport because older Python
        # urlsplit() truncates at the first "]" and allows signed ports.
        match = _BRACKETED_HOSTPORT.fullmatch(hostport)
        if not match:
            return False
        literal, port = match.groups()
        try:
            if port and not (0 <= int(port) <= 65535):
                return False
            ipaddress.IPv6Address(literal)
        except ValueError:
            return False
        return True

    host = parts.hostname
    if not host:
        return False
    try:
        decoded_host = unquote(host, errors="strict")
    except UnicodeDecodeError:
        return False
    if _has_idna_disallowed_host_char(decoded_host):
        return False
    stripped_host = _strip_idna_ignored(decoded_host)
    if not stripped_host:
        return False
    # WHATWG URL parsers IDNA-map the host before the forbidden host code
    # point check, so fullwidth forms such as U+FF3B "[" become forbidden
    # ASCII characters. NFKC folds those fullwidth variants the same way.
    mapped_host = unicodedata.normalize("NFKC", stripped_host)
    if (
        not mapped_host
        or _FORBIDDEN_DOMAIN_CHAR.search(mapped_host)
        or any(char.isspace() for char in mapped_host)
    ):
        return False
    folded_host = mapped_host.lower().replace("\u3002", ".")
    for label in folded_host.split("."):
        if label.startswith("xn--") and not _valid_punycode_label(label):
            return False
    return True


def _valid_remote_address(value: str) -> bool:
    """Check the literal HTTP(S) endpoint without resolving or contacting it."""
    if re.search(r"[\x00-\x1f\x7f]", value):
        return False

    # Copilot Shell expands $VAR and ${VAR} at runtime. Substitute a stand-in
    # for a leading variable (scheme before ://, origin otherwise) and for
    # host/port variables so a placeholder cannot hide a malformed literal
    # address. WHATWG URL parsing trims only ASCII space/control at the edges;
    # do not let str.strip() hide non-ASCII whitespace that Copilot Shell rejects.
    value = value.strip(" ")
    variable = _RUNTIME_VARIABLE
    leading = re.match(variable, value)
    if leading:
        suffix = value[leading.end():]
        if suffix.startswith("://"):
            value = "https" + suffix
        else:
            value = "https://example" + suffix
    value = re.sub(r"\[" + variable + r"\]", "[::1]", value)
    value = re.sub(variable, "1", value)

    try:
        parts = urlsplit(value)
        # Accessing .port checks both the numeric form and the range.
        _ = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and not re.search(r"[\s\\]", parts.netloc)
        and _valid_remote_host(parts)
    )


def _is_ascii(text: str) -> bool:
    # str.isascii() was added in Python 3.7; skill scripts support 3.6.
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        return False
    return True


def _has_invalid_ipv4_host(value: str) -> bool:
    """Tell whether Node's URL parser would reject the host as a bad IPv4 address.

    A host whose last label is a number is always read as IPv4 there. Short,
    octal and hexadecimal forms such as 127.1 are valid. Non-ASCII hosts are
    IDNA-mapped first, as the URL parser does; hosts with runtime variables
    are left to the runtime.
    """
    text = value.strip()
    leading = re.match(_RUNTIME_VARIABLE, text)
    if leading and text[leading.end():].startswith("://"):
        text = "https" + text[leading.end():]
    try:
        parts = urlsplit(re.sub(_RUNTIME_VARIABLE, "$", text))
        host = parts.hostname or ""
    except ValueError:
        return False
    if "[" in parts.netloc or "$" in host:
        return False
    # The URL parser decodes host bytes before interpreting IPv4 labels.
    # _valid_remote_host has already checked the percent escapes.
    host = unquote(host).lower()
    if not _is_ascii(host):
        # Node's URL parser IDNA-maps the host before IPv4 parsing, dropping
        # unconditionally ignored format chars and folding compatibility digits.
        host = _strip_idna_ignored(host)
        host = unicodedata.normalize("NFKC", str(host)).lower()
        host = host.replace("\u3002", ".")

    labels = host.split(".")
    if len(labels) > 1 and not labels[-1]:
        labels.pop()
    if not re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
        return False
    if len(labels) > 4:
        return True
    numbers = []
    for label in labels:
        # Ten decimal digits already exceed the largest IPv4 address.
        match = re.fullmatch(r"0x([0-9a-f]*)|0([0-7]*)|([1-9][0-9]{0,9})", label)
        if not match:
            return True
        hexadecimal, octal, decimal = match.groups()
        if decimal:
            numbers.append(int(decimal))
        elif octal is not None:
            numbers.append(int(octal or "0", 8))
        else:
            numbers.append(int(hexadecimal or "0", 16))
    # The last number fills every byte that the earlier ones leave open.
    return (
        any(number > 255 for number in numbers[:-1])
        or numbers[-1] >= 256 ** (5 - len(numbers))
    )


_TIMEOUT_MAX_MS = 2147483647


def _check_timeout(name: str, value) -> bool:
    """Check the optional timeout in milliseconds as Node's setTimeout reads it."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        print(
            f"ERROR: [{name}] timeout must be a number of milliseconds "
            f"(got {type(value).__name__})",
            file=sys.stderr,
        )
        return False
    if isinstance(value, float) and not math.isfinite(value):
        print(f"ERROR: [{name}] timeout must be a finite number", file=sys.stderr)
        return False
    if value <= 0:
        print(f"ERROR: [{name}] timeout must be greater than 0", file=sys.stderr)
        return False
    if value > _TIMEOUT_MAX_MS:
        print(
            f"ERROR: [{name}] timeout must not exceed {_TIMEOUT_MAX_MS}",
            file=sys.stderr,
        )
        return False
    return True


def _check_tool_list(name: str, field: str, value) -> bool:
    """Check includeTools/excludeTools as the string arrays the runtime uses."""
    if not isinstance(value, list):
        print(
            f"ERROR: [{name}] {field} must be an array of strings "
            f"(got {type(value).__name__})",
            file=sys.stderr,
        )
        return False
    ok = True
    for index, tool in enumerate(value, 1):
        if not isinstance(tool, str):
            print(
                f"ERROR: [{name}] {field} entry {index} must be a string "
                f"(got {type(tool).__name__})",
                file=sys.stderr,
            )
            ok = False
    return ok


def _check_mcp_list(field: str, value) -> bool:
    """Check mcp.allowed / mcp.excluded as Copilot Shell reads them."""
    if value is None:
        return True
    if not isinstance(value, list):
        print(
            f"ERROR: mcp.{field} must be an array of strings "
            f"(got {type(value).__name__})",
            file=sys.stderr,
        )
        return False
    ok = True
    for index, entry in enumerate(value, 1):
        if not isinstance(entry, str):
            print(
                f"ERROR: mcp.{field} entry {index} must be a string "
                f"(got {type(entry).__name__})",
                file=sys.stderr,
            )
            ok = False
    return ok


def _check_optional_fields(name: str, cfg: dict) -> bool:
    """Check the optional fields Copilot Shell reads for every transport."""
    ok = True
    timeout = cfg.get("timeout")
    if timeout is not None and not _check_timeout(name, timeout):
        ok = False
    trust = cfg.get("trust")
    if trust is not None and not isinstance(trust, bool):
        print(
            f"ERROR: [{name}] trust must be a boolean (got {type(trust).__name__})",
            file=sys.stderr,
        )
        ok = False
    for field in ("includeTools", "excludeTools"):
        value = cfg.get(field)
        if value is not None and not _check_tool_list(name, field, value):
            ok = False
    return ok


def _check_mcp_server_command(value) -> bool:
    """Check mcp.serverCommand as shell-quote and spawn read it."""
    if value is None:
        return True
    if not isinstance(value, str):
        print(
            f"ERROR: mcp.serverCommand must be a string "
            f"(got {type(value).__name__})",
            file=sys.stderr,
        )
        return False
    if value and not value.strip():
        print("ERROR: mcp.serverCommand must not be blank", file=sys.stderr)
        return False
    if "\x00" in value:
        print("ERROR: mcp.serverCommand must not contain NUL", file=sys.stderr)
        return False
    return True


def _check_mcp_settings(mcp) -> bool:
    """Check the top-level mcp settings object merged next to mcpServers."""
    if mcp is None:
        return True
    if not isinstance(mcp, dict):
        print(
            f"ERROR: mcp must be a JSON object (got {type(mcp).__name__})",
            file=sys.stderr,
        )
        return False
    ok = True
    for field in ("allowed", "excluded"):
        if field in mcp and not _check_mcp_list(field, mcp[field]):
            ok = False
    if "serverCommand" in mcp and not _check_mcp_server_command(mcp["serverCommand"]):
        ok = False
    return ok


def _check_servers(servers: dict, *, warn_unsupported: bool) -> bool:
    ok = True
    for name, cfg in servers.items():
        if (
            not isinstance(name, str)
            or not name.strip()
            or _has_ascii_control_chars(name)
        ):
            print(
                f"ERROR: [{name!r}] server name must be a non-empty string "
                "without control characters",
                file=sys.stderr,
            )
            ok = False
            continue
        if not isinstance(cfg, dict):
            print(f"ERROR: [{name}] not a JSON object", file=sys.stderr)
            ok = False
            continue

        # Must have exactly one transport indicator
        has = [f for f in ("command", "httpUrl", "url") if f in cfg]
        if not has:
            print(f"ERROR: [{name}] missing transport field (command/httpUrl/url)", file=sys.stderr)
            ok = False
        elif len(has) > 1:
            print(f"ERROR: [{name}] has multiple transport fields ({', '.join(has)}); "
                  f"use exactly one of command/httpUrl/url", file=sys.stderr)
            ok = False
        elif has == ["command"]:
            # JSON can represent NUL, but process launchers cannot pass it in argv.
            command = cfg["command"]
            if isinstance(command, str) and "\x00" in command:
                print(f"ERROR: [{name}] command must not contain NUL", file=sys.stderr)
                ok = False
            args = cfg.get("args")
            if isinstance(args, list) and any(
                isinstance(arg, str) and "\x00" in arg for arg in args
            ):
                print(f"ERROR: [{name}] args must not contain NUL", file=sys.stderr)
                ok = False
            # Copilot Shell hands cwd to Node's spawn, which throws for any
            # other type or a NUL and fails with ENOENT for "". null starts
            # in the current directory there, as when cwd is left out.
            cwd = cfg.get("cwd")
            if cwd is not None and not isinstance(cwd, str):
                print(
                    f"ERROR: [{name}] cwd must be a string (got {type(cwd).__name__})",
                    file=sys.stderr,
                )
                ok = False
            elif isinstance(cwd, str) and "\x00" in cwd:
                print(f"ERROR: [{name}] cwd must not contain NUL", file=sys.stderr)
                ok = False
            elif cwd == "":
                print(
                    f"ERROR: [{name}] cwd must not be empty; "
                    "omit it to use the current directory",
                    file=sys.stderr,
                )
                ok = False
        for field in has:
            value = cfg[field]
            if not isinstance(value, str) or not value.strip():
                print(
                    f"ERROR: [{name}] {field} must be a non-empty string "
                    f"(got {type(value).__name__})",
                    file=sys.stderr,
                )
                ok = False
            elif field in ("httpUrl", "url") and not _valid_remote_address(value):
                print(
                    f"ERROR: [{name}] {field} must be an absolute HTTP(S) URL "
                    "with a host and a valid optional port",
                    file=sys.stderr,
                )
                ok = False
            elif field in ("httpUrl", "url") and _has_invalid_ipv4_host(value):
                print(
                    f"ERROR: [{name}] {field} has an invalid IPv4 address; each "
                    "part must be 0-255, and a colon must separate the port",
                    file=sys.stderr,
                )
                ok = False

        if not _check_optional_fields(name, cfg):
            ok = False

        if has in (["httpUrl"], ["url"]):
            headers = cfg.get("headers")
            if isinstance(headers, dict) and not _check_header_syntax(name, headers):
                ok = False

        if has == ["command"] and "args" in cfg:
            args = cfg["args"]
            if not isinstance(args, list) or not all(
                isinstance(arg, str) for arg in args
            ):
                print(
                    f"ERROR: [{name}] args must be an array of strings", file=sys.stderr
                )
                ok = False

        for field in ("env", "headers"):
            if field not in cfg:
                continue
            entries = cfg[field]
            if not isinstance(entries, dict):
                print(
                    f"ERROR: [{name}] {field} must be a JSON object "
                    f"(got {type(entries).__name__})",
                    file=sys.stderr,
                )
                ok = False
                continue
            stdio_env = field == "env" and has == ["command"]
            for index, (key, value) in enumerate(entries.items(), 1):
                # Child processes receive non-empty NUL-terminated NAME=VALUE strings.
                if stdio_env and (not key or "=" in key or "\x00" in key):
                    print(
                        f"ERROR: [{name}] env entry {index} has an invalid name. "
                        "Variable names cannot be empty or contain '=' or NUL.",
                        file=sys.stderr,
                    )
                    ok = False
                elif not isinstance(value, str) or "\x00" in value:
                    print(
                        f"ERROR: [{name}] {field} entry {index} "
                        "must be a string without NUL",
                        file=sys.stderr,
                    )
                    ok = False

        if warn_unsupported:
            bad = FORBIDDEN_FIELDS & cfg.keys()
            if bad:
                print(
                    f"WARNING: [{name}] has unsupported fields: {bad}", file=sys.stderr
                )

    return ok


def _install_signal_handlers():
    """Turn HUP/TERM into SystemExit so staging cleanup finally blocks run."""
    def _terminate(signum, _frame):
        signal.signal(signum, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for name in ("SIGHUP", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _terminate)
        except (OSError, ValueError):
            pass


def main():
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--check":
        _validate_config_path(args[1])
        check(_expand_home_path(args[1]))
        return

    if len(args) == 3 and args[0] != "--check" and args[1] == "--merge":
        _validate_config_path(args[2])
        merge(args[0], _expand_home_path(args[2]))
        return

    print(__doc__)
    sys.exit(1)


def _report_stdout_failure(what, error):
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
    # Python flushes sys.stdout at shutdown; point it at devnull so a closed
    # pipe cannot raise again and change the exit status.
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        if devnull != target:
            try:
                os.dup2(devnull, target)
            finally:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass
    return 1


def _run_cli():
    """Run main() and report closed or failed stdout writes with status 1."""
    code = 0
    try:
        main()
    except BrokenPipeError as error:
        return _report_stdout_failure("MCP validation result", error)
    except SystemExit as error:
        if isinstance(error.code, str):
            sys.stderr.write(error.code + "\n")
            code = 1
        elif error.code not in (None, 0):
            code = error.code if isinstance(error.code, int) else 1
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except OSError as error:
            return _report_stdout_failure("MCP validation result", error)
    return code


def _utf8_stream(stream):
    """Return a UTF-8 view of *stream* on Python 3.6, which lacks reconfigure()."""
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8", errors=stream.errors)
        return stream
    buffer = getattr(stream, "buffer", None)
    if buffer is None:
        return stream
    return io.TextIOWrapper(
        buffer,
        encoding="utf-8",
        errors=getattr(stream, "errors", None) or "strict",
        line_buffering=getattr(stream, "line_buffering", False),
    )


if __name__ == "__main__":
    _install_signal_handlers()
    # Callers decode both pipes as UTF-8. Preserve each stream's error policy.
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is not None:
            setattr(sys, name, _utf8_stream(stream))
    _exit_code = _run_cli()
    if _exit_code:
        sys.exit(_exit_code)
